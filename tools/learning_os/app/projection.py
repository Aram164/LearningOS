"""Publication of the generated projection, and reads of a provably current manifest."""

from __future__ import annotations

import json
from pathlib import Path

from learning_os.app.lock import escalate_operator_lock as _escalate_operator_lock
from learning_os.app.lock import operator_lock as _operator_lock
from learning_os.derive.projection import (
    build_backlinks,
    build_manifest,
    generate_all,
    stable_generated_at,
    write_outputs,
)
from learning_os.derive.projection.common import git_state as _git_state
from learning_os.domain.failures import ProjectionInputChanged
from learning_os.domain.snapshot import Repo
from learning_os.domain.transaction import StagedPublication
from learning_os.store.derived.model import DerivedError
from learning_os.store.derived.remembered import keep as keep_remembered
from learning_os.store.diary import DiaryError
from learning_os.store.fingerprint import (
    canonical_fingerprint,
    seed_source_fingerprint,
)
from learning_os.store.loader import load_repo
from learning_os.store.manifest_identity import (
    IDENTITY_FILENAME,
    bytes_sha256,
    check_identity,
    manifest_text,
    observe_inputs,
)
from learning_os.store.personal import his_part, joined, note_unseen


def _check_inputs_stable(root: Path, inputs_before: dict | None) -> None:
    """Refuse exposure when an input moved since it was observed.

    Covers the non-canonical identity inputs (materials, operations,
    code, contract). Canonical movement is checked against the prepared
    snapshot at exposure. A refusal publishes nothing: the prior valid
    pair stays exactly as it was and a retry rebuilds from live state.
    """
    if inputs_before is None:
        return
    after = observe_inputs(root)
    if any(after.get(key) != value for key, value in inputs_before.items()):
        raise ProjectionInputChanged(
            "projection inputs changed during publication; retry",
            changed_paths=(), changed_paths_total=0,
        )


def _check_canonical_stable(root: Path, snapshot: str | None) -> None:
    if snapshot is None:
        return
    live = f"sha256:{canonical_fingerprint(root)}"
    if live != snapshot:
        raise ProjectionInputChanged(
            "canonical state changed during projection publication "
            f"(projected {snapshot}, actual {live})",
            changed_paths=(), changed_paths_total=0,
        )


def staged_from_outputs(repo, outputs: dict, *, inputs_before: dict | None = None,
                        canonical_before: str | None = None,
                        canonical_stat_before: str | None = None) -> StagedPublication:
    """The one exposure boundary for already-built outputs.

    Every publication path — transaction, manual generation, and
    publish-on-read — exposes through here, so the final stability check
    (pinned inputs and canonical snapshot, observed again at exposure)
    cannot be bypassed by a path that built its outputs elsewhere.
    """
    root = repo.root
    if IDENTITY_FILENAME not in outputs:
        raise ProjectionInputChanged(
            "projection inputs changed during publication; retry",
            changed_paths=(), changed_paths_total=0,
        )
    # The sidecar repeats the snapshot, and reading it does not mean parsing 18 MB.
    snapshot = json.loads(outputs[IDENTITY_FILENAME]).get("snapshot_id")

    def expose() -> None:
        _check_inputs_stable(root, inputs_before)
        if canonical_stat_before is not None:
            # Stat-only identity: publish-on-read already paid for the
            # content snapshot, and a second content walk would break
            # its bounded-hash budget. Any realistic move changes the
            # stat digest; content is proven by the snapshot check the
            # caller already made against the manifest stamp.
            from learning_os.store.fingerprint import canonical_stat_digest

            if canonical_stat_digest(root) != canonical_stat_before:
                raise ProjectionInputChanged(
                    "canonical state changed during projection publication; retry",
                    changed_paths=(), changed_paths_total=0,
                )
        else:
            _check_canonical_stable(root, canonical_before or snapshot)
        write_outputs(repo, outputs)

    return StagedPublication(
        snapshot=snapshot, expose=expose, paths=tuple(sorted(outputs)))


def prepare_repo(repo, *, inputs_before: dict | None = None,
                 canonical_before: str | None = None,
                 outputs: dict[str, str] | None = None) -> StagedPublication:
    """Build every output from *repo* without exposing any of it.

    ``outputs`` are the ones a second process already built from this same
    loaded *repo*. They pass every check below like freshly built ones.

    The identity sidecar is the build's own stability proof: ``generate_all``
    omits it when a pinned input moved mid-build, so its absence refuses
    here instead of publishing a manifest readiness would call pending.
    ``canonical_before`` is the fingerprint observed before *repo* was
    loaded; a canonical move since then refuses even when the manifest
    stamp was hashed after the move from the stale loaded state.
    """
    root = repo.root
    if outputs is None:
        outputs = generate_all(repo, inputs_before=inputs_before)
    staged = staged_from_outputs(
        repo, outputs, inputs_before=inputs_before,
        canonical_before=canonical_before)
    _check_inputs_stable(root, inputs_before)
    _check_canonical_stable(root, canonical_before)
    return staged


def publish_with_paths(root: Path) -> list[str]:
    """Rebuild and publish generated/ atomically under the exclusive operator lock."""
    with _operator_lock(root):
        inputs_before = observe_inputs(root)
        canonical_before = f"sha256:{canonical_fingerprint(root)}"
        repo = load_repo(root)
        staged = prepare_repo(
            repo, inputs_before=inputs_before, canonical_before=canonical_before)
        staged.expose()
        keep_remembered(root)
        return list(staged.paths)


def publish(root: Path) -> None:
    publish_with_paths(root)


def publish_repo(repo, *, inputs_before: dict | None = None) -> None:
    staged = prepare_repo(repo, inputs_before=inputs_before)
    staged.expose()


class _LazyRepo:
    """``load_repo`` deferred to first attribute access (reuse fast path).

    ``_fresh_manifest_and_repo`` serves the stored manifest without parsing
    canonical inputs; callers that only read the manifest never pay for the
    load (measured: load 0.24 s of a 2.0 s read). The first attribute access
    loads once; afterwards this answers exactly like the real repo.
    """

    def __init__(self, root: Path) -> None:
        self._lazy_root = root
        self._lazy_repo = None

    def resolve(self) -> Repo:
        """Load once; the owning ``ReadSession`` counts and keeps the result."""
        if self._lazy_repo is None:
            self._lazy_repo = load_repo(self._lazy_root)
        return self._lazy_repo

    def __getattr__(self, name: str):
        return getattr(self.resolve(), name)


class _LazyJoined:
    """The library as he sees it, loaded on first use like the plan it lies over."""

    def __init__(self, plan: Repo | _LazyRepo) -> None:
        self._lazy_plan = plan
        self._lazy_seen: Repo | None = None

    def resolve(self) -> Repo:
        if self._lazy_seen is None:
            plan = self._lazy_plan
            self._lazy_seen = joined(plan if isinstance(plan, Repo) else plan.resolve())
        return self._lazy_seen

    def __getattr__(self, name: str):
        return getattr(self.resolve(), name)


def _try_reuse_manifest(root: Path, live_snapshot: str, *, restamp: bool) -> dict | None:
    """The stored manifest when it provably describes current state, else None.

    Every mismatch, missing file, or parse error answers None so the caller
    rebuilds exactly as before; a partially matching or corrupt file is
    never served. Contract/git failures propagate: the fresh build raises
    them identically, so swallowing them here would serve reads the fresh
    path refuses.
    """
    try:
        raw = (root / "generated/manifest.json").read_bytes()
        identity = json.loads((root / "generated" / IDENTITY_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # The sidecar pins the exact manifest bytes it describes: a pair caught
    # mid-publication (or a hand-touched file) never passes as current.
    if not isinstance(identity, dict) or identity.get("manifest_sha256") != bytes_sha256(raw):
        return None
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    try:
        current, _reason = check_identity(
            root, manifest, identity, live_snapshot=live_snapshot)
    except (OSError, ValueError, DerivedError):
        return None
    if not current:
        return None
    if restamp:
        # Runtime metadata is restamped so the served manifest equals a fresh
        # build byte for byte: git state can move (a docs-only commit) while
        # every pinned input still matches.
        manifest["_generated"]["generated_at"] = stable_generated_at(root)
        revision, dirty = _git_state(root)
        manifest["_generated"]["source_revision"] = revision
        manifest["_generated"]["source_dirty"] = dirty
    return manifest


def fresh_manifest_and_repo(
    root: Path, *, snapshot_id: str | None = None, restamp: bool = False,
) -> tuple[dict, object]:
    """A current manifest plus the repo it was built from.

    The manifest is served from the stored build when it is provably
    current, otherwise rebuilt exactly as before; a read that rebuilt under
    its own escalated lock then publishes the rebuild the way generation
    does, so the next read is served by reuse. ``restamp`` refreshes
    the served ``_generated`` runtime metadata (git state, timestamp) to
    what a fresh build would stamp; pass it only when the caller surfaces
    ``_generated`` (today: full bootstrap) — it costs several git queries
    and every other read answers from payload keys the check already
    verified.
    """
    from learning_os.app.read_session import current_session

    session = current_session(root)
    if session is not None and session.manifest is not None and not restamp:
        return session.manifest, session.model
    # Every projection read takes the operator lock shared: concurrent
    # current-manifest reads proceed together, and acquisition still runs
    # crash recovery first (escalating when a journal awaits it), so
    # single-ID reads, batch reads, and bootstrap all observe
    # transaction-consistent post-recovery state instead of disagreeing
    # after a kill (JF-21). Re-entrant: callers already holding the lock
    # (batch inspect, bootstrap, gateway dispatch) pass straight through,
    # staying exclusive when they already are.
    with _operator_lock(root, shared=True):
        # Snapshot-bound callers already computed this under the same lock;
        # sharing it keeps a reuse read at two hashes and a rebuild read
        # at three (see test_bounded_read_hashes_thrice_with_seeded_manifest).
        live = snapshot_id if snapshot_id is not None else f"sha256:{canonical_fingerprint(root)}"
        reused = _try_reuse_manifest(root, live, restamp=restamp)
        if reused is not None:
            return reused, _LazyRepo(root)
        # Stale or missing: drop the shared lock, take the exclusive one,
        # re-check the identity (a writer may have published while the
        # shared lock was down), then build. Never upgrade in place. When
        # the caller already held the lock exclusive, nothing dropped and
        # the snapshot above is still the same instant — no re-hash.
        dropped = _escalate_operator_lock(root, for_projection=True)
        if dropped:
            live = f"sha256:{canonical_fingerprint(root)}"
        reused = _try_reuse_manifest(root, live, restamp=restamp)
        if reused is not None:
            return reused, _LazyRepo(root)
        # Observed before anything is loaded, so an input that moves during
        # the build can only cost a later rebuild, never a stale hit.
        inputs_before = _observe_before_publishing(root) if dropped else None
        repo = load_repo(root)
        if snapshot_id is not None:
            seed_source_fingerprint(repo, live)
        generated_at = stable_generated_at(root)
        backlinks = build_backlinks(repo, generated_at)
        manifest = build_manifest(repo, generated_at, backlinks)
        if inputs_before is not None:
            published = _publish_rebuild(
                repo, generated_at, backlinks, manifest, live, inputs_before)
            if published is not None:
                return json.loads(published), repo
        # Match the published manifest representation, including nested key order,
        # so the single CLI encoder produces identical bytes on cache hit and miss.
        return json.loads(manifest_text(manifest)), repo


def _observe_before_publishing(root: Path) -> dict | None:
    """The identity inputs before a publishing rebuild loads; None if unobservable.

    Observation reads inputs the rebuild itself never touches (the code tree,
    the operations bundles, ``materials/``). A read that cannot observe them
    still answers exactly as it would without publication; it only publishes
    nothing, so the next read rebuilds as before.
    """
    try:
        return observe_inputs(root)
    except Exception:
        return None


def _publish_rebuild(repo, generated_at: str, backlinks: dict, manifest: dict,
                     live: str, inputs_before: dict) -> str | None:
    """Publish a read's rebuild exactly as generation would; its manifest text.

    Only a read that escalated its own shared lock gets here: it holds the
    exclusive lock, so no gateway write interleaves, and it is never inside a
    writer's transaction (a caller that already held the lock exclusive
    publishes through its own commit). It publishes only a build of one
    instant: the stamped snapshot is the one hashed under the exclusive lock
    before loading, and every other identity input observed after the build
    equals its value before loading. Anything else — a moved input, a view
    that refuses or fails, an unwritable ``generated/`` — publishes nothing
    and returns None, leaving the stored pair exactly as stale as it was: the
    cost is a later rebuild, never a stale hit, and the read's own answer is
    the one it would have served without publishing.
    """
    if (manifest.get("_generated") or {}).get("snapshot_id") != live:
        return None
    try:
        from learning_os.store.fingerprint import canonical_stat_digest

        stat_before = canonical_stat_digest(repo.root)
        outputs = generate_all(
            repo, generated_at, backlinks=backlinks, manifest=manifest,
            inputs_before=inputs_before,
        )
        raw_identity = outputs.get(IDENTITY_FILENAME)
        if raw_identity is None:
            return None
        identity = json.loads(raw_identity)
        if any(identity.get(key) != value for key, value in inputs_before.items()):
            return None
        # Expose through the same final stability check as transaction
        # and manual publication, reusing the outputs just built: an
        # input that moved after the rebuild refuses here and leaves
        # the stored pair exactly as stale as it was.
        staged_from_outputs(
            repo, outputs, inputs_before=inputs_before,
            canonical_stat_before=stat_before).expose()
    except Exception:
        # Publication refreshes disposable derived files; the same builders
        # run unguarded on every canonical write and `make views`, which
        # surface a real defect loudly. A read must not fail because of it.
        return None
    return outputs["manifest.json"]


def fresh_manifest(root: Path, *, snapshot_id: str | None = None,
                    restamp: bool = False) -> dict:
    manifest, _ = fresh_manifest_and_repo(root, snapshot_id=snapshot_id, restamp=restamp)
    return manifest


def view_of_him(root: Path) -> dict:
    """What his private part changes in the current overview, boards included, for the interface."""
    from learning_os.derive.projection.private_view import boards_of_him, private_view

    manifest, repo = fresh_manifest_and_repo(root)
    answer = {"contract": "private-overview-v1", "available": True, "rows": {}, "gone": {}, "sections": {},
              "snapshot_id": manifest["_generated"]["snapshot_id"]}
    try:
        his = his_part(root)
    except DiaryError as exc:
        note_unseen(exc)
        return {**answer, "available": False}
    has_terms = any(name in fields for fields in his.fields.values() for name in ("semester", "semesters"))
    boards = boards_of_him(manifest, _LazyJoined(repo).resolve()) if has_terms else None
    return {**answer, **private_view(manifest, his, boards)}


def manifest_and_repo_as_he_sees(
    root: Path, *, snapshot_id: str | None = None, restamp: bool = False,
) -> tuple[dict, object]:
    """``fresh_manifest_and_repo`` with his private part laid over both (ADR-038).

    Where the diary cannot be read this is the plan alone, and the answer says so (``unseen``).
    """
    from learning_os.derive.projection.private_view import private_view, with_private_view

    manifest, repo = fresh_manifest_and_repo(root, snapshot_id=snapshot_id, restamp=restamp)
    seen = _LazyJoined(repo)
    try:
        return with_private_view(manifest, private_view(manifest, his_part(root))), seen
    except DiaryError as exc:
        note_unseen(exc)
        return manifest, seen


def manifest_as_he_sees(root: Path, *, snapshot_id: str | None = None, restamp: bool = False) -> dict:
    return manifest_and_repo_as_he_sees(root, snapshot_id=snapshot_id, restamp=restamp)[0]

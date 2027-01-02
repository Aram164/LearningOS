"""Proposal preflight checks on a staged shadow copy (SPEC §11.3).

``check_proposal`` stages the proposal's writes and deletes on a shadow
copy of the canonical roots, validates exactly once, and returns the
reviewable check record. Nothing here commits: the shadow is removed on
the way out. ``_staged_shadow`` is the helper moved from
``commands/module.py``, extended with ``deletes`` and byte-tolerant writes.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from learning_os.app.context import OpContext
from learning_os.app.proposal import TransactionProposal
from learning_os.derive.validation import validate
from learning_os.domain.snapshot import Repo
from learning_os.store.contracts.write_scopes import path_segment, relative_path
from learning_os.store.fs import (
    atomic_write_bytes_exclusive,
    atomic_write_text_exclusive,
)
from learning_os.store.loader import load_repo
from learning_os.store.revisions import load_revisions
from learning_os.store.transactions import transaction_artifacts
from learning_os.store.warning_baseline import (
    delta,
    load_baseline,
    signatures_from_issues,
)

#: What a staged copy leaves out. ``knowledge/attachments`` is linked instead;
#: ``curriculum/quarantine`` is prospective planning, deliberately opened only
#: by a promotion, which supplies the one catalog write it wants validated.
_NOT_COPIED = frozenset({
    ".git", ".obsidian", ".pytest_cache", ".venv", "generated", "migration", "tests", "tools",
    "__pycache__", "knowledge/attachments", "curriculum/quarantine",
})


def _try_clone(source: Path, target: Path) -> bool:
    """Clone one file or folder via APFS ``clonefile``, links as links.

    APFS clones a whole folder in one call and shares its blocks until one side
    changes, so 3,748 files take 0.03 s instead of 0.6 s. Apple advises against
    cloning very large directory hierarchies in one call; for 3,748 files it is
    fine. Returns False outside macOS or whenever cloning is refused so the
    caller falls back to copying.
    """
    clone = getattr(ctypes.CDLL(None), "clonefile", None) if sys.platform == "darwin" else None
    return clone is not None and clone(os.fsencode(source), os.fsencode(target), 1) == 0


#: The handler proves their form, pages, near notes and guards. Nobody reads the staged
#: library, and the commit that follows validates all of it (ADR-037).
_VALIDATED_AT_COMMIT = frozenset({"study.save", "study.take-back"})


@contextlib.contextmanager
def staged_shadow(root: Path, writes: Mapping[Path, str | bytes],
                   deletes: Iterable[Path] = ()) -> Iterator[Path]:
    """A shadow copy of ``repository/`` carrying planned writes, no canonical I/O.

    Content validation runs here; the real-tree perimeter layer runs against
    ``root`` because the shadow has no wrapper by design.

    ``deletes`` paths are taken out of the copy, so the shadow proves absence
    the same way it proves staged content. Byte writes go through the engine's
    atomic byte writer; text writes through the shared atomic text writer.
    """
    with tempfile.TemporaryDirectory(prefix="learningos-plan-check-") as tmp:
        shadow = Path(tmp) / "repository"
        shadow.mkdir()
        split = {name.split("/")[0] for name in _NOT_COPIED if "/" in name}
        for child in root.iterdir():
            if child.name in _NOT_COPIED:
                continue
            child_target = shadow / path_segment(child.name)
            if child.name not in split or child.is_symlink():
                if not _try_clone(child, child_target):
                    if child.is_dir() and not child.is_symlink():
                        shutil.copytree(child, child_target, symlinks=True, dirs_exist_ok=True)
                    else:
                        shutil.copy2(child, child_target, follow_symlinks=False)
                continue
            child_target.mkdir()
            for part in child.iterdir():
                if f"{child.name}/{part.name}" not in _NOT_COPIED:
                    part_target = child_target / path_segment(part.name)
                    if not _try_clone(part, part_target):
                        if part.is_dir() and not part.is_symlink():
                            shutil.copytree(part, part_target, symlinks=True, dirs_exist_ok=True)
                        else:
                            shutil.copy2(part, part_target, follow_symlinks=False)
        for raw in deletes:
            try:
                doomed = shadow / relative_path(
                    Path(raw).resolve().relative_to(root.resolve()).as_posix()
                )
            except ValueError:
                continue
            if doomed.is_dir() and not doomed.is_symlink():
                shutil.rmtree(doomed)
            else:
                doomed.unlink(missing_ok=True)
        attachments = root / "knowledge" / "attachments"
        if attachments.exists():
            link = shadow / "knowledge" / "attachments"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(attachments, target_is_directory=True)
        for external_name in ("materials", "projects"):
            external = root.parent / external_name
            if external.exists():
                (shadow.parent / external_name).symlink_to(external, target_is_directory=True)
        for path, content in writes.items():
            try:
                lexical_rel = path.relative_to(root)
            except ValueError:
                lexical_rel = None
            if lexical_rel is not None:
                cursor = root
                for part in lexical_rel.parts:
                    cursor = cursor / part
                    if cursor.is_symlink():
                        raise ValueError(f"planned write traverses symlink: {path}")
            try:
                rel = path.resolve().relative_to(root.resolve())
            except ValueError:
                raise ValueError(f"planned write escapes repository: {path}") from None
            rel_posix = rel.as_posix()
            if rel_posix == "knowledge/attachments" or rel_posix.startswith("knowledge/attachments/"):
                raise ValueError(f"planned write targets read-only attachments link: {path}")
            target = shadow / rel
            if isinstance(content, bytes):
                atomic_write_bytes_exclusive(
                    target, content, boundary=shadow, durable=False, error_factory=ValueError
                )
            else:
                atomic_write_text_exclusive(
                    target, content, boundary=shadow, durable=False, error_factory=ValueError
                )
        yield shadow


@dataclass(frozen=True)
class EnvironmentFinding:
    """One blocking issue about the disk, not about the staged content.

    ``layer`` names the checker that produced it (``perimeter`` or ``tree``)
    and ``code`` already carries the contract prefix. Classification stays
    with the producer: no consumer has to re-parse the message text.
    """

    layer: str
    code: str
    path: str
    message: str

    def __str__(self) -> str:
        location = f" [{self.path}]" if self.path else ""
        return f"E {self.code}: {self.message}{location}"

    def as_dict(self) -> dict[str, str]:
        return {"layer": self.layer, "code": self.code,
                "path": self.path, "message": self.message}


def _perimeter_findings(root: Path) -> list[EnvironmentFinding]:
    """Blocking perimeter issues from the real wrapper tree."""
    from learning_os.store.contracts import perimeter as _perimeter

    return [
        EnvironmentFinding("perimeter", f"PERIMETER-{issue.code}",
                           issue.path, issue.message)
        for issue in _perimeter.check(root)
        if issue.severity == "E"
    ]


def _tree_findings(root: Path) -> list[EnvironmentFinding]:
    """Blocking tree-contract issues from the real repository root."""
    from learning_os.store.contracts import tree_contract as _tree_contract

    return [
        EnvironmentFinding("tree", f"TREE-{issue.code}",
                           issue.path, issue.message)
        for issue in _tree_contract.check(root)
        if issue.severity == "E"
    ]


def real_environment_findings(root: Path) -> list[EnvironmentFinding]:
    """The two layers that describe the repository on disk, in live format.

    Content validation runs in a shadow copy of ``repository/`` alone, where
    both checkers are silent by design (no wrapper anchors, no ``tools/``
    applicability anchors). The live transaction validates the real tree and
    refuses on ``PERIMETER-*`` and ``TREE-*`` errors — so a preflight that
    omits these layers passes while the application fails. Synthetic
    repositories without a declaration stay silent, exactly as in live
    validation.

    The write set is not consulted: these layers say whether the tree the
    writes will land in is the tree the contracts describe.
    """
    return [*_perimeter_findings(root), *_tree_findings(root)]


def real_perimeter_errors(root: Path) -> list[str]:
    """Environment errors from the real wrapper tree, in live format."""
    return [str(finding) for finding in _perimeter_findings(root)]


def real_tree_errors(root: Path) -> list[str]:
    """The declared shape of the repository on disk, in live format."""
    return [str(finding) for finding in _tree_findings(root)]


def impact_of(before: Repo, after: Repo) -> dict[str, object]:
    """What a change means for him, in the words his surfaces use."""
    from learning_os.app.study_replies import (
        render_lecture,
        render_practice_lecture,
        render_practice_topic,
        render_topic,
    )
    from learning_os.derive.semantics.change_impact import analyze_change_impact

    return analyze_change_impact(
        before,
        after,
        topic_renderer=render_topic,
        lecture_renderer=render_lecture,
        practice_topic_renderer=render_practice_topic,
        practice_lecture_renderer=render_practice_lecture,
    ).to_dict()


def _staged_findings(
    ctx: OpContext, proposal: TransactionProposal, *, include_impact: bool,
) -> tuple[list[str], list[str], dict[str, object] | None]:
    """Refusals, new warning signatures and the impact report of the staged content."""
    root = ctx.root
    impact_dict: dict[str, object] | None = None
    with staged_shadow(root, proposal.writes, proposal.deletes or ()) as shadow:
        staged_repo = load_repo(shadow)
        issues = validate(staged_repo, online=False, receipt_targets_root=root)
        if proposal.validate_extra is not None:
            payload_errors = [str(error)
                              for error in proposal.validate_extra(staged_repo, issues)]
        else:
            payload_errors = [str(issue) for issue in issues
                              if issue.severity == "E"]
        signatures, _ = signatures_from_issues(issues)
        baseline, _ = load_baseline(root)
        regressions, _repairs = delta(baseline, signatures)
        if include_impact:
            impact_dict = impact_of(ctx.repo(), staged_repo)
    return payload_errors, regressions, impact_dict


def check_proposal(
    ctx: OpContext,
    proposal: TransactionProposal,
    *,
    include_impact: bool = False,
) -> dict:
    """Stage the proposal on a shadow copy, validate once, return the record.

    The record carries the capability, the ok flag, the refusal list, the
    staged run's warning regressions against the real tree's baseline, the
    live snapshot, the current revisions for the proposal's artifacts, and
    the sorted relative write/delete lists. When ``include_impact=True``,
    also attaches the learner-facing ``impact`` report computed against the
    same staged snapshot. Exactly one ``validate`` call, and none where the commit
    alone validates: then ``validated`` is false. The shadow is removed before returning.
    """
    root = ctx.root
    write_rels: list[str] = []
    for path in proposal.writes:
        try:
            rel = Path(path).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            raise ValueError(
                f"planned write escapes repository: {path}") from None
        write_rels.append(rel)
    delete_rels: list[str] = []
    for path in (proposal.deletes or ()):
        try:
            rel = Path(path).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            raise ValueError(
                f"planned delete escapes repository: {path}") from None
        delete_rels.append(rel)
    payload_errors: list[str] = []
    regressions: list[str] = []
    impact_dict: dict[str, object] | None = None
    validated = proposal.capability not in _VALIDATED_AT_COMMIT
    if validated:
        payload_errors, regressions, impact_dict = _staged_findings(
            ctx, proposal, include_impact=include_impact)
    # The two layers that describe the repository ON DISK cannot be answered
    # by the shadow; they are read from the real root, exactly as the live
    # transaction reads them. They stay in their own list so a refusal can say
    # the environment failed without blaming the payload.
    environment_findings = real_environment_findings(root)
    environment_errors = [str(finding) for finding in environment_findings]
    if environment_errors:
        # A plan gate composes the real perimeter layer into its own refusal
        # list as well. That line is the same environment failure, not a
        # second content error, so report each environment failure once and
        # in its own category.
        blocked = set(environment_errors)
        payload_errors = [error for error in payload_errors
                          if error not in blocked]
    errors = [*payload_errors, *environment_errors]
    if payload_errors and environment_errors:
        failure_class = "mixed"
    elif environment_errors:
        failure_class = "environment"
    elif payload_errors:
        failure_class = "content"
    else:
        failure_class = "ok"
    revisions = load_revisions(root)
    artifacts = transaction_artifacts(
        root, proposal.artifact_ids, proposal.writes,
        proposal.deletes or ())
    record = {
        "schema": 1,
        "capability": proposal.capability,
        "ok": not errors,
        "errors": errors,
        # ``payload_errors`` is the staged-content/gate refusal list. It can
        # describe a pre-existing repository-content problem as well as one
        # the proposal introduced, so it is a category, not a causal claim.
        "payload_errors": payload_errors,
        "environment_errors": environment_errors,
        "environment_findings": [finding.as_dict()
                                 for finding in environment_findings],
        "failure_class": failure_class,
        "validated": validated,
        "warnings_delta": regressions,
        "expected_snapshot": ctx.snapshot_id(),
        "expected_revisions": {
            artifact: revisions.get(artifact, 0)
            for artifact in artifacts
        },
        "writes": sorted(write_rels),
        "deletes": sorted(delete_rels),
    }
    if impact_dict is not None:
        record["impact"] = impact_dict
    return record


def environment_guidance(record: Mapping[str, object]) -> str:
    """Lawful recovery steps for one check record's environment findings.

    The guidance follows each finding's own category, because an undeclared
    stray, a managed-material shadow, an unmanaged material, a stale pending
    disposition and a tree-contract failure have different lawful fixes. It
    proposes no automatic action: the contract, the disk and any disposition
    stay operator-owned and unchanged.
    """
    findings = record.get("environment_findings")
    steps: list[str] = []
    for row in findings if isinstance(findings, list) else []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "")
        named = str(row.get("path") or "") or "the named path"
        if code == "PERIMETER-UNDECLARED":
            step = (
                f"give {named} a declared purpose and owner in "
                "system/contracts/perimeter.yaml, move it into the declared "
                "directory that owns it (course material belongs under "
                "LearningOS/materials), or — for a stray awaiting your "
                "decision — record it in the contract's pending_disposition, "
                "naming what must be proved before disposal; that keeps a "
                "known stray visible, it does not make the path a home")
        elif code == "PERIMETER-SHADOW":
            step = (
                f"the file at {named} duplicates a managed copy; remove the "
                "duplicate only after the managed copy is proved intact and "
                "backed up")
        elif code == "PERIMETER-UNMANAGED-MATERIAL":
            step = (
                f"move {named} into LearningOS/materials and ingest it so "
                "material:// resolves; declaring it in place leaves the "
                "material outside the managed tree")
        elif code == "PERIMETER-STALE-PENDING":
            step = (
                "the path named in pending_disposition is gone from disk; "
                "remove that stale entry from system/contracts/perimeter.yaml")
        elif code.startswith("PERIMETER-"):
            step = f"restore the declared wrapper shape for {named}"
        elif code.startswith("TREE-"):
            step = (
                "restore the repository tree declared by system/contracts/"
                f"tree-contract.yaml ({named}); a declaration that must "
                "change is changed through the normal contract process, and "
                "the ARCHITECTURE tree block is generated, never hand-edited")
        else:
            step = f"restore the declared environment ({code or 'unknown finding'})"
        if step not in steps:
            steps.append(step)
    if not steps:
        return ""
    return "lawful recovery: " + "; ".join(steps)


def check_refusal_message(record: Mapping[str, object]) -> str:
    """The seal refusal for one failed check record, by failure class.

    Payload-only refusals keep the historical sentence byte-for-byte: nine
    procedure transcripts quote it. An environment-only refusal says the
    payload cannot fix the failure and names the lawful recovery; a mixed
    refusal reports both categories without hiding either.
    """
    payload_errors = [str(error) for error in record.get("payload_errors") or []]
    environment_errors = [str(error)
                          for error in record.get("environment_errors") or []]
    errors = [str(error) for error in record.get("errors") or []] \
        or ["the check failed"]
    guidance = environment_guidance(record)
    if environment_errors and payload_errors:
        return (
            "; ".join(payload_errors)
            + "; fix the payload and seal again. The environment also fails: "
            + "; ".join(environment_errors)
            + ". Changing the payload alone cannot resolve the environment "
              "failure"
            + (f"; {guidance}" if guidance else "")
            + "; correct both, then rerun "
              "`.venv/bin/python tools/los.py validate` before sealing again")
    if environment_errors:
        return (
            "; ".join(environment_errors)
            + "; this is an environment failure, not a payload failure: "
              "changing the payload cannot fix it"
            + (f"; {guidance}" if guidance else "")
            + "; rerun `.venv/bin/python tools/los.py validate` before "
              "sealing again")
    return "; ".join(errors) + "; fix the payload and seal again"

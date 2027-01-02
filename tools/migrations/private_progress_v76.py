#!/usr/bin/env python3
"""Move what the plan files say about him into his private diary (ADR-038).

By itself it changes nothing and counts what would move. With ``--apply`` one transaction puts
the plan's own words in every place, after the diary holds what stood there. The new files and
the diary together have to read exactly as the library did before, or nothing changes at all.

Stopped at any point, the same command finishes the move. A second run finds nothing to do.
There is no way back into the public files: what is wrong afterwards is repaired forward.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, SequenceNode

from learning_os.app.commit import commit_proposal
from learning_os.app.context import OpContext
from learning_os.app.lock import operator_lock
from learning_os.app.proposal import TransactionProposal
from learning_os.domain.personal import (
    APART_SINCE,
    COORDINATION_SECTIONS,
    LEDGERS,
    NEXT_ACTION,
    Change,
    Personal,
    his_sections,
    lay_over,
    lay_sections,
    page_says,
    personal_part,
    plan_records,
    plan_says,
)
from learning_os.domain.snapshot import Repo
from learning_os.store import observations
from learning_os.store.contracts.gateway import (
    GatewayRequestContext,
    gateway_request_context,
    verified_gateway_snapshot,
)
from learning_os.store.contracts.migration_lifecycle import retired_migration
from learning_os.store.diary import DiaryError
from learning_os.store.loader import load_repo
from learning_os.store.personal import his_part, ledger_text
from learning_os.store.revisions import load_revisions

MIGRATION = "private-progress-v76"
SUPPORTED_THROUGH = 76
MARKER = (
    f"id: {MIGRATION}\n"
    "type: plan-kept-apart\n"
    "since: '{day}'\n"
    "rule: system/adr/ADR-038-progress-apart-from-the-plan-2027-01-02.md\n"
)


@dataclasses.dataclass
class Move:
    """What goes into the diary, and what the public files say instead."""

    changes: list[Change]
    writes: dict[Path, str]
    deletes: list[Path]
    artifacts: set[str]

    def digest(self, root: Path) -> str:
        """Names this exact move by its public result, so that it can be approved and repeated."""
        files = {path.relative_to(root).as_posix(): hashlib.sha256(text.encode()).hexdigest()
                 for path, text in self.writes.items()}
        gone = [path.relative_to(root).as_posix() for path in self.deletes]
        return hashlib.sha256(json.dumps([sorted(files.items()), gone]).encode()).hexdigest()


def _entry(node: MappingNode, name: str) -> tuple[Node, Node]:
    return next((key, value) for key, value in node.value if key.value == name)


def _last_line(node: Node) -> int:
    """The last line of a value itself: a block's own end mark already lies behind it."""
    if isinstance(node, MappingNode) and node.value and not node.flow_style:
        return _last_line(node.value[-1][1])
    if isinstance(node, SequenceNode) and node.value and not node.flow_style:
        return _last_line(node.value[-1])
    return node.end_mark.line - (node.end_mark.column == 0 and node.end_mark.line > node.start_mark.line)


def _edited(text: str, edits: list[tuple[MappingNode, str, object]]) -> str:
    """The same file with single fields replaced or taken out, every other line untouched."""
    lines = text.splitlines(keepends=True)
    for node, name, value in sorted(edits, key=lambda edit: -_entry(edit[0], edit[1])[0].start_mark.line):
        key, old = _entry(node, name)
        first, last = key.start_mark.line, _last_line(old)
        indent = lines[first][:key.start_mark.column]
        said = [] if value is None else [f"{indent}{name}: {json.dumps(value) if not isinstance(value, str) else value}\n"]
        if value is None and indent.strip():
            raise ValueError(f"'{name}' opens its list entry and cannot be taken out")
        lines[first:last + 1] = said
    return "".join(lines)


def _plan_files(repo: Repo) -> Iterator[tuple[Path, str]]:
    """Each plan file that says something about him, as the plan alone would say it."""
    by_file: dict[Path, list[tuple[str, str, dict[str, object]]]] = {}
    for record in plan_records(repo):
        said = plan_says(record.kind, record.data)
        if said:
            by_file.setdefault(record.path, []).append((record.kind, record.address, said))
    for path, found in by_file.items():
        text = path.read_text(encoding="utf-8")
        top = yaml.compose(text, Loader=yaml.SafeLoader)
        edits, wanted = [], yaml.safe_load(text)
        for kind, address, said in found:
            node, row = top, wanted
            if kind == "stage":
                place = next(index for index, stage in enumerate(wanted["stages"])
                             if stage["id"] == address.partition("/")[2])
                node, row = _entry(top, "stages")[1].value[place], wanted["stages"][place]
            for name, value in said.items():
                edits.append((node, name, value))
                row[name] = value
                if value is None:
                    del row[name]
        new = _edited(text, edits)
        if yaml.safe_load(new) != wanted:
            raise ValueError(f"{path.relative_to(repo.root)}: its lines cannot be changed one by one")
        yield path, new


def plan_move(repo: Repo, his: Personal) -> Move:
    """Everything the public files still say about him. What the diary already knows stays as it is."""
    move = Move([], dict(_plan_files(repo)), [], set())

    def keep(address: str, name: str, value: object, course: str) -> None:
        if name not in his.fields.get(address, {}):
            move.changes.append(Change(address, name, value, course))

    for record in plan_records(repo):
        for name in plan_says(record.kind, record.data):
            keep(record.address, name, record.data[name], record.course)
            move.artifacts.add(str(record.data["id"]) if record.kind != "stage"
                               else record.address.partition(":")[2].partition("/")[0])
    pages = [(f"workspace:{page.id}", page, (NEXT_ACTION,)) for page in repo.workspaces.values()]
    if repo.coordination is not None:
        pages.append(("coordination:", repo.coordination, COORDINATION_SECTIONS))
    for address, page, headings in pages:
        said = page_says(page.body, headings)
        if said:
            text = page.path.read_text(encoding="utf-8")
            head = text[:len(text) - len(page.body)] if text.endswith(page.body) else ""
            move.writes[page.path] = head + lay_sections(text[len(head):], said)
            move.artifacts.add(address.removeprefix("workspace:").removesuffix(":"))
            for name, value in his_sections(page.body, tuple(said)).items():
                keep(address, name, value, "")
    for workspace in repo.workspaces.values():
        for ledger in (workspace.path.with_name(name) for name in LEDGERS):
            if ledger.is_file() and ledger.stat().st_size:
                rel = ledger.relative_to(repo.root).as_posix()
                move.writes[ledger] = ""
                move.artifacts.add(workspace.id)
                kept_rows = {json.dumps(row, sort_keys=True, ensure_ascii=False)
                             for row in his.rows.get(rel, ())}
                for line in ledger.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        row = json.loads(line)
                        if json.dumps(row, sort_keys=True, ensure_ascii=False) not in kept_rows:
                            move.changes.append(Change(rel, "row", row, adds_row=True))
    if repo.resume_pointer is not None and repo.resume_pointer_path is not None:
        keep("resume:", "pointer", repo.resume_pointer, "")
        move.deletes.append(repo.resume_pointer_path)
        move.artifacts.add("resume")
    return move


def parts(repo: Repo) -> dict[str, object]:
    """Every record of ``repo`` as he sees it, frozen in memory (including ledger files on disk)."""
    found: dict[str, object] = {"resume:": repo.resume_pointer}
    for record in plan_records(repo):
        found[record.address] = {name: value for name, value in record.data.items()
                                 if name != "stages" and value not in (None, [])}
    for page in repo.workspaces.values():
        found[f"workspace:{page.id}"] = (page.meta, his_sections(page.body, (NEXT_ACTION,)),
                                         page.section("Objective"))
        for ledger in (page.path.with_name(name) for name in LEDGERS):
            rows = [json.loads(line) for line in ledger_text(repo, ledger).splitlines() if line.strip()]
            found[ledger.relative_to(repo.root).as_posix()] = rows
    if repo.coordination is not None:
        found["coordination:"] = his_sections(repo.coordination.body, COORDINATION_SECTIONS)
    return found


def differences(before: Repo | dict[str, object], after: Repo | dict[str, object]) -> list[str]:
    """Where two libraries do not say the same about him and his plan, record by record."""
    one = parts(before) if isinstance(before, Repo) else before
    two = parts(after) if isinstance(after, Repo) else after
    return [name for name in sorted(one.keys() | two.keys()) if one.get(name) != two.get(name)]


def _request(move: Move, root: Path, snapshot: str) -> GatewayRequestContext:
    capability, digest = f"migration.{MIGRATION}", "sha256:" + move.digest(root)
    return GatewayRequestContext(
        request_id=f"{MIGRATION}-{digest[7:23]}", idempotency_key=f"{MIGRATION}-{digest[7:23]}",
        capability=capability, channel="operator", intent_sha256=digest,
        approval_kind="operator-approval", approval_subject_sha256=digest, expected_snapshot=snapshot)


def run(root: Path, *, approved: str | None = None) -> dict[str, object]:
    """Count the move, or make it when ``approved`` names exactly this one."""
    root = root.resolve()
    retired = retired_migration(root, MIGRATION, supported_through=SUPPORTED_THROUGH)
    if retired is not None:
        raise SystemExit(retired.message())
    with operator_lock(root):
        ctx = OpContext(root=root, operation=f"migration.{MIGRATION}", channel="operator",
                        invocation="command", gateway=None)
        try:
            plan, his = ctx.plan(), his_part(root, whole=True)
        except DiaryError as exc:
            return {"ok": False, "moved": False, "error": f"his private notes cannot be read, so nothing moves: {exc}"}
        before, move = parts(lay_over(plan, his)), plan_move(plan, his)
        marker = root / APART_SINCE
        report: dict[str, object] = {
            "ok": True, "moved": False, "digest": move.digest(root), "files": len(move.writes) + len(move.deletes),
            "facts_to_keep": len(move.changes),
            "already_private": marker.is_file() and not move.writes and not move.deletes}
        if approved is None or report["already_private"]:
            return report
        if approved != report["digest"]:
            return {**report, "ok": False, "error": "the library changed since this move was approved"}
        after_him = _with(his, move.changes)

        def reads_the_same(staged: Repo, issues: Sequence[object]) -> list[object]:
            errors = [issue for issue in issues if getattr(issue, "severity", "") == "E"]
            return errors or [f"{name} would read differently" for name in
                              differences(before, lay_over(staged, after_him))]

        request, known = _request(move, root, ctx.snapshot_id()), load_revisions(root)
        artifacts = sorted(move.artifacts) or [MIGRATION]
        proposal = TransactionProposal(
            capability=request.capability,
            writes={**move.writes, marker: MARKER.format(day=observations.today().isoformat())},
            deletes=tuple(move.deletes), artifact_ids=artifacts,
            expected_revisions={name: known.get(name, 0) for name in artifacts},
            validate_extra=reads_the_same, about_him=tuple(move.changes))
        with gateway_request_context(request), verified_gateway_snapshot(root, request.expected_snapshot):
            outcome = commit_proposal(ctx, proposal)
        if outcome.code:
            return {**report, "ok": False, "error": "; ".join(str(issue) for issue in outcome.issues[:12])}
        wrong = differences(before, lay_over(load_repo(root), his_part(root, whole=True)))
        return {**report, "ok": not wrong, "moved": True, "receipt": outcome.confirmation.get("receipt_path"),
                **({"error": "reads differently now: " + ", ".join(wrong[:12])} if wrong else {})}


def _with(his: Personal, changes: Sequence[Change]) -> Personal:
    """His part once these facts are in the diary as well."""
    new = personal_part([{"events": [change.event("new", "") for change in changes]}])
    fields = {address: {**new.fields.get(address, {}), **his.fields.get(address, {})}
              for address in his.fields.keys() | new.fields.keys()}
    rows = {path: [*his.rows.get(path, ()), *new.rows.get(path, ())]
            for path in his.rows.keys() | new.rows.keys()}
    return Personal(fields, rows)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--apply", metavar="DIGEST", help="make exactly the move that was counted with this digest")
    args = parser.parse_args(argv)
    report = run(args.root.resolve(), approved=args.apply)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

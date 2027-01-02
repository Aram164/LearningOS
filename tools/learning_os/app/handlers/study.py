"""The study agent's save and take-back handlers (ADR-031; Step 3).

`study.save` and `study.take-back` are admitted only at the `study-chat`
ingress or with a normal approval. In Step 3 the save path keeps checked
explanations, exercises, loose connections and Aram's guesses in one
transaction; package 3.3 adds taking back and the readable kept list.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypedDict, cast

import yaml

from learning_os.app.context import OpContext
from learning_os.app.proposal import Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.derive.projection.atlas import resolve_domain_id, resolve_topic_domains
from learning_os.derive.retention import (
    PassageIndex,
    closest_passages,
    comparable_notes,
    note_beliefs,
)
from learning_os.derive.surroundings import nearest_topics
from learning_os.derive.validation import validate
from learning_os.domain import note_form, note_math
from learning_os.domain.failures import TransactionIdempotencyConflict, WriteRefused
from learning_os.domain.practice import (
    exercise_label,
    exercise_marker,
    exercise_provenance,
    exercise_title,
    extracted_tasks,
    task_identity,
)
from learning_os.domain.relations import (
    MAX_EVIDENCE,
    MAX_QUOTE_CHARS,
    EvidenceBinding,
    connection_of_evidence_item,
    connection_row,
    evidence_item_id,
    evidence_rows,
    guess_row,
    quote_on_page,
    restored_row,
    same_page,
    strengthened_row,
    withdrawn_row,
    without_page,
)
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.study_items import (
    DISAGREEMENTS,
    EXERCISE_ORIGINS,
    EXPLANATION_KINDS,
    LOOSE_RELATION_KINDS,
    MAX_ITEMS,
    PROGRAM_WRITTEN_FIELDS,
    VERDICTS,
)
from learning_os.domain.study_items import (
    ITEM_FIELDS as _ITEM_FIELDS,
)
from learning_os.domain.study_items import (
    LIMITS as _LIMITS,
)
from learning_os.domain.topic_names import (
    TopicNameIndex,
    build_topic_index,
    find,
    fold,
    language,
    named_lecture,
    names,
)
from learning_os.store import observations
from learning_os.store.codec import render_exact_note
from learning_os.store.contracts.gateway import (
    INGRESS_CLI,
    INGRESS_STUDY_CHAT,
    INGRESS_UI,
    current_gateway_request,
    request_artifact_id,
)
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.contracts.study_delegation import (
    STUDY_DELEGATION,
    delegation_problem,
    parse_study_delegation,
)
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.materials.handles import MaterialResolver, source_relative_material_path
from learning_os.store.practice import (
    note_protection,
    verified_binding,
    verified_page,
)
from learning_os.store.receipt_chain import (
    fold_contribution_states,
    receipt_run,
    study_action,
)
from learning_os.store.receipt_chain import (
    later_change as _later_change,
)
from learning_os.store.receipt_chain import (
    receipt_ids as _receipt_ids,
)
from learning_os.store.receipt_chain import (
    receipt_run_items as _receipt_run_items,
)
from learning_os.store.study_store import (
    StudyConflictError,
    StudyExerciseExistsError,
    StudyStore,
    StudyStoreError,
    StudyUncertainError,
    exercise_content_sha256,
)
from learning_os.store.transactions import parse_expected_revisions

STUDY_CAPABILITIES = frozenset({"study.save", "study.take-back"})
RELATION_ARTIFACT = "registry-concept-relations"
NOTES_PREFIX = Path("knowledge/notes")
WRONG_ENTRANCE = (
    "study.save is only open to the study chat. In a work session use "
    "note.create or concept.relations.change."
)
_HANDLE_RE = re.compile(r"^([0-9a-f]{12}):([1-9][0-9]*)(?:-([1-9][0-9]*))?$")
_RUN_RE = re.compile(r"^run-[0-9]{8}-[0-9a-f]{8}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_REJECTED_REASON = "rejected by Aram"
_NOTE_ID_RE = re.compile(r"^note-[a-z0-9]+(?:-[a-z0-9]+)*$")

Item = TypedDict("Item", {
    "type": str, "about": str, "also": list[str], "kind": str,
    "title": str, "shows": str, "needs": str, "leaves_out": str,
    "text": str, "pages": list[str], "also_used": list[str],
    "other_language": str, "compared": list[dict[str, str]],
    "from": str, "to": str, "reason": str, "page": str, "quote": str,
    "task": str, "solution": str | None, "solution_by": str | None,
    "origin": str, "place": str | None, "number": str | int | None,
}, total=False)


class PageInfo(TypedDict):
    sha: str
    material_path: str
    material_relpath: str
    pages_total: int
    content: bytes
    owner: str | None
    live_path: Path


class Resolved(TypedDict, total=False):
    about_kind: str
    about_id: str
    concept_id: str | None
    also: list[tuple[str, str, str | None]]
    from_id: str
    to_id: str
    page_info: PageInfo
    pages: list[int]
    start: int
    end: int
    also_texts: list[str]
    disagrees: list[tuple[str, str]]
    page_num: int
    admission_binding: dict[str, object]


class RelationRegistry(TypedDict):
    relations: list[dict[str, object]]


def _item_refusal(sentence: str, index: int | None, total: int, site: str) -> WriteRefused:
    if index is not None and total > 1:
        message = f"Not saved, item {index}: {sentence}"
    else:
        message = f"Not saved: {sentence}"
    return WriteRefused(message, site=site, exit_code=2)


def _refusal(sentence: str, site: str) -> WriteRefused:
    return _item_refusal(sentence, None, 1, site)


def _day(iso: str) -> str:
    return note_form.day(iso)


def _slug(text: str) -> str:
    import unicodedata

    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.casefold()).strip("-")


def _note_id(prefix: str, repo: Repo, taken: set[str]) -> tuple[str, str]:
    base = prefix if len(prefix) <= 60 else prefix[:60].rstrip("-")
    if not _NOTE_ID_RE.fullmatch(base):
        base = "note-study"
    candidate = base
    serial = 2
    while candidate in repo.notes or candidate in taken:
        suffix = f"-{serial}"
        candidate = base[: 60 - len(suffix)].rstrip("-") + suffix
        serial += 1
    return candidate, candidate


def study_permission_state(root: Path) -> dict[str, object]:
    """The live state of study-agent.yaml for callers that only report it."""
    path = root / STUDY_DELEGATION
    raw: bytes | None = None
    if not path.is_symlink() and path.is_file():
        try:
            raw = path.read_bytes()
        except OSError:
            raw = None
    else:
        raw = None
    status = parse_study_delegation(raw, observations.now().date())
    return {
        "state": status.state,
        "expires": status.expires,
        "today": observations.today().isoformat(),
    }


def study_delegation(root: Path) -> tuple[dict[str, object], str]:
    """The active study-agent permission and SHA-256 of its exact bytes."""
    path = root / STUDY_DELEGATION
    raw: bytes | None = None
    problem = f"{STUDY_DELEGATION} is missing"
    if path.is_symlink() or not path.is_file():
        raise _item_refusal(
            f"the study-agent permission is not active: {problem}",
            None, 1, "study.save.delegation",
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _item_refusal(
            f"the study-agent permission is not active: {STUDY_DELEGATION} is unreadable ({exc})",
            None, 1, "study.save.delegation",
        ) from exc
    status = parse_study_delegation(raw, observations.now().date())
    if not status.active or status.data is None or status.digest is None:
        raise _item_refusal(
            f"the study-agent permission is not active: {delegation_problem(status)}",
            None, 1, "study.save.delegation",
        )
    return dict(status.data), status.digest


# ---------------------------------------------------------------- form checks


def _check_string(item: Item, field: str, index: int, total: int,
                  *, required: bool = True, limit: int | None = None) -> str | None:
    value = item.get(field)
    if value is None:
        if required:
            raise _item_refusal(f"the {field} is missing.", index, total, "study.save.missing-field")
        return None
    if not isinstance(value, str):
        raise _item_refusal(f"the {field} must be text.", index, total, "study.save.bad-field")
    if required and not value.strip():
        raise _item_refusal(f"the {field} is empty.", index, total, "study.save.empty-field")
    max_length = _LIMITS.get(field) if limit is None else limit
    if max_length is not None and len(value) > max_length:
        raise _item_refusal(
            f"the {field} has {len(value)} characters, at most {max_length}.",
            index, total, "study.save.too-long",
        )
    return value


def _compared_rows(raw: object, index: int, total: int) -> list[dict[str, str]]:
    """What the agent says about the passages that come near, checked for form."""
    rows: list[dict[str, str]] = []
    for row in raw if isinstance(raw, list) else [] if raw is None else [raw]:
        if (
            not isinstance(row, dict) or set(row) - {"with", "says", "why"}
            or not isinstance(row.get("with"), str) or not isinstance(row.get("why", ""), str)
        ):
            raise _item_refusal(
                "compared is a list of {with, says, why}.", index, total, "study.save.bad-compared",
            )
        place, says, why = row["with"].strip(), row.get("says"), " ".join(row.get("why", "").split())
        if says == "same":
            raise _item_refusal(
                f"{place} says the same already. Save nothing and name it in your answer.",
                index, total, "study.save.says-the-same",
            )
        if not isinstance(says, str) or says not in VERDICTS:
            raise _item_refusal(
                f'says must be one of: {", ".join(VERDICTS)}.', index, total, "study.save.bad-compared",
            )
        if says in DISAGREEMENTS and not why:
            raise _item_refusal(
                f"say in one sentence why this and {place} disagree (why).",
                index, total, "study.save.bad-compared",
            )
        if len(why) > _LIMITS["why"]:
            raise _item_refusal(
                f'the why has {len(why)} characters, at most {_LIMITS["why"]}.',
                index, total, "study.save.too-long",
            )
        rows.append({"with": place, "says": says, "why": why})
    return rows


def _check_compared(
    repo: Repo, material: MaterialResolver, item: Item, index: int, total: int, *, about: str,
    indexes: dict[str | None, PassageIndex] | None = None,
) -> list[tuple[str, str]]:
    """Refuse a text that nobody compared with the notes that come closest to it.

    Accept either a close passage on the resolved topic or a global match.
    Return disagreements as (note ID or page label, sentence).
    """
    out: list[tuple[str, str]] = []
    for row in item["compared"]:
        place = row["with"]
        if _HANDLE_RE.fullmatch(place):
            label = _format_also(material, repo, place, index, total)
        elif place in repo.notes:
            label = place
        else:
            raise _item_refusal(
                f'"{place}" is neither a note nor a page handle like 0123456789ab:4.',
                index, total, "study.save.bad-compared",
            )
        if row["says"] in DISAGREEMENTS:
            out.append((label, f"{row['says']}: {row['why']}"))
    spoken = language(item["shows"], "")
    if spoken and spoken == language(item["other_language"], ""):
        raise _item_refusal(
            "other_language is in the same language as shows. Write the claim once in German "
            "and once in English: his notes are in both.",
            index, total, "study.save.same-language",
        )
    claim = "\n".join((item["title"], item["shows"], item["other_language"]))
    # A shared term (e.g. paths) can fill the global list with another subject.
    # Require positive text overlap even on topic. Keep both global searches.
    texts = (claim, f"{claim}\n{item['text']}")
    indexes = {} if indexes is None else indexes
    for topic in (about, None):
        if topic not in indexes:
            indexes[topic] = PassageIndex(comparable_notes(repo, about=topic), repo.root)
    near = {
        row["id"]: row["title"]
        for notes, limit in ((indexes[about], 3), (indexes[None], 5))
        for text in texts for row in closest_passages(notes, text, limit=limit)
    }
    if near and near.keys().isdisjoint(row["with"] for row in item["compared"]):
        closest = ", ".join(f'"{title}" ({nid})' for nid, title in list(near.items())[:5])
        raise _item_refusal(
            f"compared names none of the notes that come closest: {closest}. Read them. If one "
            "says the same, save nothing; if not, say in compared how yours stands to it.",
            index, total, "study.save.not-compared",
        )
    return out


def _validate_item_form(item: object, index: int, total: int) -> Item:
    if not isinstance(item, dict):
        raise _item_refusal("an item must be an object.", index, total, "study.save.item-not-object")
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in _ITEM_FIELDS:
        raise _item_refusal(
            "an item needs a type: explanation, connection, guess or exercise.",
            index, total, "study.save.unknown-type",
        )
    allowed = _ITEM_FIELDS[kind]
    unknown = sorted(set(item) - allowed)
    for field in unknown:
        if field in PROGRAM_WRITTEN_FIELDS:
            raise _item_refusal(
                f'"{field}" is written by the program. Leave it out.',
                index, total, "study.save.program-field",
            )
        raise _item_refusal(
            f'"{field}" is not a field of a {kind} item.',
            index, total, "study.save.unknown-field",
        )
    out = cast(Item, dict(item))
    if kind == "explanation":
        for field in ("about", "kind", "title", "shows", "needs", "leaves_out", "text", "other_language"):
            _check_string(out, field, index, total)
        if out["kind"] not in EXPLANATION_KINDS:
            raise _item_refusal(
                f'kind "{out["kind"]}" is not one of the six explanation kinds.',
                index, total, "study.save.bad-kind",
            )
        if len(out["title"]) > 60:
            raise _item_refusal(
                f'the title has {len(out["title"])} characters, at most 60.',
                index, total, "study.save.too-long",
            )
        for field_name, field_value in (
            ("text", out["text"]),
            ("shows", out["shows"]),
            ("needs", out["needs"]),
            ("leaves_out", out["leaves_out"]),
            ("other_language", out["other_language"]),
        ):
            math_issues = note_math.check_note_math(field_value)
            if math_issues:
                raise _item_refusal(
                    f"in {field_name}, {note_math.format_math_refusal(math_issues)}",
                    index, total, "study.save.plain-math",
                )
        pages = out.get("pages")
        if not isinstance(pages, list) or not pages or any(not isinstance(p, str) or not p.strip() for p in pages):
            raise _item_refusal(
                "an explanation needs pages as a non-empty list of FILE:PAGE handles.",
                index, total, "study.save.bad-pages",
            )
        also = out.get("also", [])
        if also is None:
            also = []
        if not isinstance(also, list) or any(not isinstance(a, str) or not a.strip() for a in also):
            raise _item_refusal("also must be a list of topic names.", index, total, "study.save.bad-also")
        if len(also) > 2:
            raise _item_refusal("an explanation has at most two further topics under also.", index, total, "study.save.too-many-also")
        also_used = out.get("also_used", [])
        if also_used is None:
            also_used = []
        if not isinstance(also_used, list) or any(not isinstance(a, str) or not a.strip() for a in also_used):
            raise _item_refusal("also_used must be a list of places.", index, total, "study.save.bad-also-used")
        out["compared"] = _compared_rows(out.get("compared"), index, total)
        out["also"] = [a.strip() for a in also]
        out["also_used"] = [a.strip() for a in also_used]
        out["pages"] = [p.strip() for p in pages]
    elif kind in ("connection", "guess"):
        for field in ("from", "kind", "to", "reason"):
            _check_string(out, field, index, total)
        if out["kind"] == "requires":
            raise _item_refusal(
                '"must know first" changes the order he studies in and needs a '
                "curating session. Choose a loose kind, or only say it.",
                index, total, "study.save.requires",
            )
        if out["kind"] not in LOOSE_RELATION_KINDS:
            raise _item_refusal(
                f'kind "{out["kind"]}" is not a loose connection kind.',
                index, total, "study.save.bad-kind",
            )
        if kind == "connection":
            _check_string(out, "page", index, total)
            quote = _check_string(out, "quote", index, total)
            assert quote is not None
            words = quote.split()
            if len(words) < 3:
                raise _item_refusal(
                    f"a quote has {len(words)} words; use at least 3 words from the page.",
                    index, total, "study.save.bad-quote-length",
                )
            if len(quote) > MAX_QUOTE_CHARS:
                raise _item_refusal(
                    f"the quote has {len(quote)} characters, at most {MAX_QUOTE_CHARS} can be "
                    "stored. Take the part that shows the connection.",
                    index, total, "study.save.bad-quote-length",
                )
    else:  # exercise
        for field in ("about", "task"):
            _check_string(out, field, index, total)
        origin = out.get("origin")
        if origin == "unknown":
            origin = out["origin"] = "other"
        if not isinstance(origin, str) or origin not in EXERCISE_ORIGINS:
            raise _item_refusal(
                'who wrote this exercise? Say "aram", "agent", "official" or '
                '"other". Unknown counts as "other".',
                index, total, "study.save.origin-unknown",
            )
        solution = out.get("solution")
        solution_by = out.get("solution_by")
        if solution_by == "unknown":
            solution_by = out["solution_by"] = "other"
        if solution is not None and not isinstance(solution, str):
            raise _item_refusal("solution must be text or null.", index, total, "study.save.bad-solution")
        if isinstance(solution, str) and solution.strip():
            if solution_by not in EXERCISE_ORIGINS:
                raise _item_refusal(
                    'who wrote the solution? Say "aram", "agent", "official" or "other".',
                    index, total, "study.save.solution-by-unknown",
                )
        elif solution_by is not None and solution_by not in EXERCISE_ORIGINS:
            raise _item_refusal(
                'who wrote the solution? Say "aram", "agent", "official" or "other".',
                index, total, "study.save.solution-by-unknown",
            )
        place = out.get("place")
        if place is not None and not isinstance(place, str):
            raise _item_refusal("place must be text or null.", index, total, "study.save.bad-place")
        number = out.get("number")
        if number is not None and not isinstance(number, (str, int)):
            raise _item_refusal("number must be text, an integer or null.", index, total, "study.save.bad-number")
        if isinstance(number, bool):
            raise _item_refusal("number must be text, an integer or null.", index, total, "study.save.bad-number")
        for field_name, field_value in (
            ("task", out["task"]),
            ("solution", solution if isinstance(solution, str) else ""),
        ):
            if field_value:
                math_issues = note_math.check_note_math(field_value)
                if math_issues:
                    raise _item_refusal(
                        f"in {field_name}, {note_math.format_math_refusal(math_issues)}",
                        index, total, "study.save.plain-math",
                    )
    return out


# ------------------------------------------------------------ name and page res


def _unit_dicts(repo: Repo) -> dict[str, dict[str, object]]:
    return {uid: unit.data for uid, unit in repo.units.items()}


def _resolve_about(
    word: str, repo: Repo, index: TopicNameIndex | None, index_: int, total: int, *,
    topics_only: bool = False,
) -> tuple[str, str, str | None]:
    cid = find(word, repo.concepts, index=index)
    if cid is not None:
        return "topic", cid, cid
    if topics_only:
        raise _item_refusal(_unknown_name_sentence(word, repo, index), index_, total, "study.save.unknown-topic")
    wanted = fold(word)
    points = [
        node
        for unit in repo.units.values()
        for node in ((unit.data.get("knowledge_map") or {}).get("nodes") or [])
        if isinstance(node, dict)
        and (node.get("id") == word or fold(str(node.get("title") or "")) == wanted)
    ]
    if len(points) == 1:
        return "point", str(points[0]["id"]), None
    units = _unit_dicts(repo)
    if word in repo.units:
        return "lecture", word, None
    matches = [
        uid for uid, data in units.items()
        if fold(str(data.get("title") or "")) == wanted
    ]
    if len(matches) == 1:
        return "lecture", matches[0], None
    lecture = named_lecture(word, units, None)
    if lecture is not None:
        return "lecture", lecture, None
    raise _item_refusal(_unknown_name_sentence(word, repo, index), index_, total, "study.save.unknown-topic")


def _unknown_name_sentence(word: str, repo: Repo, index: TopicNameIndex | None) -> str:
    near_ids = nearest_topics(repo.root, [[word]], index or build_topic_index(repo.concepts))[0]
    labels = [names(repo.concepts[cid])[0] for cid in near_ids[:3]]
    nearby = ", ".join(f'"{label}"' for label in labels) if labels else "none"
    return f'no topic, lecture point or lecture is called "{word}". Nearest: {nearby}.'


def _material_file_info(
    resolver: MaterialResolver,
    repo: Repo,
    prefix: str,
    page: int,
    end: int | None,
    index: int,
    total: int,
) -> PageInfo:
    """Resolve one current handle through the shared material contract."""
    handle, why, detail = resolver.resolve_detail(prefix)
    if handle is None:
        if why == "boundary":
            raise WriteRefused(
                "material path escapes materials/",
                site="study.save.material-boundary",
                exit_code=2,
            )
        if why == "file-changed":
            raise _item_refusal(
                f"the file for {prefix} changed since it was indexed; open it again.",
                index, total, "study.save.stale-file",
            )
        if why in ("unreadable", "bad-material"):
            raise _item_refusal(
                f"the file for {prefix} cannot be read: {detail.get('error')}",
                index, total, "study.save.page-missing",
            )
        raise _item_refusal(
            f"No file begins with {prefix}. The handles stand in the replies of material-search and inspect.",
            index, total, "study.save.unknown-file",
        )
    bad = None
    if page > handle.pages_total:
        bad = page
    elif end is not None and end > handle.pages_total:
        bad = end
    if bad is not None:
        raise _item_refusal(
            f"{Path(handle.material_path).name} has {handle.pages_total} pages, not {bad}.",
            index, total, "study.save.page-missing",
        )
    if len(handle.owners) != 1:
        why = "belongs to more than one source" if handle.owners else "belongs to no registered source"
        raise _item_refusal(
            f"the file for {prefix} {why}; it cannot be cited as one source's evidence.",
            index, total, "study.save.ambiguous-source",
        )
    owner = handle.owners[0]
    relpath = source_relative_material_path(repo, handle.material_path, owner)
    resolver.register_content(handle.sha256, handle.content, handle.live_path)
    return {
        "sha": handle.sha256,
        "material_path": handle.material_path,
        "material_relpath": relpath,
        "pages_total": handle.pages_total,
        "content": handle.content,
        "owner": owner,
        "live_path": handle.live_path,
    }


def _source_label(repo: Repo, owner: str | None, material_path: str) -> str:
    if owner and owner in repo.sources:
        title = str(repo.sources[owner].get("title") or "").strip()
        if title:
            return title.split("—")[0].strip() or title
    return Path(material_path).name


def _readable(page_text: str) -> bool:
    return len(re.sub(r"\W", "", page_text)) >= 40


def _span_label(first: int, last: int) -> str:
    return f"pdf p. {first}" if first == last else f"pdf pp. {first}–{last}"


def _locator(first: int, last: int) -> str:
    return f"pdf p. {first}" if first == last else f"pdf pp. {first}–{last}"


# ------------------------------------------------------ rejection and duplicates


def _receipt_day_for(root: Path, identifiers: Sequence[str]) -> str:
    """The day of the newest receipt touching one of ``identifiers``.

    Receipt names sort by time, so the first match from the end is the newest;
    a file is parsed only when its text names an identifier at all.
    """
    wanted = set(identifiers)
    receipts = root / "operations" / "transactions"
    for path in sorted(receipts.glob("transaction-*.yaml"), reverse=True):
        try:
            text = path.read_text(encoding="utf-8")
            if not any(identifier in text for identifier in wanted):
                continue
            data = yaml.safe_load(text)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(data, dict) or not wanted & _receipt_ids(data):
            continue
        committed = data.get("committed_at")
        if isinstance(committed, str):
            return committed[:10]
    return observations.today().isoformat()


def _exercise_notes(repo: Repo) -> list[Note]:
    return [
        note for note in repo.notes.values()
        if note.meta.get("role") in ("exercise-bank", "mock-exam")
    ]


def _exercise_records(
    repo: Repo,
) -> list[tuple[Note, dict[str, object], list[tuple[str, str]]]]:
    """Extract every exercise note once per save/take-back request."""
    return [
        (note, exercise_provenance(note.body), extracted_tasks(note.id, note.meta.get("role"), note.body or ""))
        for note in _exercise_notes(repo)
    ]


def _rejected_explanation_records(
    repo: Repo,
) -> list[tuple[Note, str | None, str, set[int]]]:
    """Index deprecated user-reviewed explanation bindings once per request."""
    out: list[tuple[Note, str | None, str, set[int]]] = []
    for note in repo.notes.values():
        meta = note.meta
        if meta.get("state") != "deprecated" or meta.get("semantic_review") != "user-reviewed":
            continue
        binding = meta.get("material_analysis")
        if not isinstance(binding, dict):
            continue
        anchors = binding.get("anchors") if isinstance(binding.get("anchors"), list) else []
        topic = anchors[0].get("topic") if anchors and isinstance(anchors[0], dict) else None
        if topic is None:
            concepts = meta.get("concepts") if isinstance(meta.get("concepts"), list) else []
            topic = concepts[0] if concepts else None
        raw_inspected = binding.get("inspected_range")
        inspected = raw_inspected if isinstance(raw_inspected, dict) else {}
        raw_start, raw_end = inspected.get("start"), inspected.get("end")
        if type(raw_start) is not int or type(raw_end) is not int:
            continue
        out.append((
            note, str(topic) if topic is not None else None,
            str(binding.get("recorded_source_digest", "")),
            set(range(raw_start, raw_end + 1)),
        ))
    return out


def _private_exercise_records(root: Path, site: str) -> list[dict[str, object]]:
    try:
        return StudyStore(root).exercises(include_inactive=True)
    except StudyStoreError as exc:
        raise _refusal(f"the private study folder could not be read: {exc}", site) from exc


def _same_private_exercise(record: Mapping[str, object], item: Item) -> bool:
    """The same task text, or the same numbered task of the same place."""
    if task_identity(str(record.get("task") or "")) == task_identity(str(item["task"])):
        return True
    place, number = item.get("place"), item.get("number")
    return (
        place is not None and number is not None
        and record.get("place") == place
        and record.get("number") is not None
        and exercise_label(record.get("number")) == exercise_label(number)
    )


def _is_private_exercise(item: Mapping[str, object]) -> bool:
    return item.get("type") == "exercise" and item.get("origin") in ("official", "other")


def _same_rejected_claim(note: Note, item: Item) -> bool:
    """A topic change or different PDF cannot re-authorize the same qualified claim."""
    def clean(value: str) -> str:
        # Keep symbol case, inequalities, signs and logical qualifiers.
        return " ".join(value.split()).strip(" .")
    saved = tuple(map(clean, note_beliefs(note.body)))
    parts = tuple(clean(str(item[key])) for key in ("shows", "needs", "leaves_out"))
    return all(parts) and parts == saved


def _check_rejected(
    root: Path, repo: Repo, item: Item, resolved: Resolved,
    index: int, total: int, *,
    exercise_records: Sequence[tuple[Note, dict[str, object], list[tuple[str, str]]]] | None = None,
    rejected_records: Sequence[tuple[Note, str | None, str, set[int]]] | None = None,
    private_records: Sequence[Mapping[str, object]] = (),
) -> None:
    kind = item["type"]
    if kind in ("connection", "guess"):
        pair = {resolved["from_id"], resolved["to_id"]}
        for row in repo.relations:
            if row.get("status") != "vetoed":
                continue
            if {row.get("from"), row.get("to")} != pair:
                continue
            name = f"{row.get('from')}.{row.get('type')}.{row.get('to')}"
            day = _receipt_day_for(root, [name])
            raise _item_refusal(
                f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                index, total, "study.save.rejected",
            )
    elif kind == "explanation":
        page = resolved["page_info"]
        wanted_pages = set(resolved["pages"])
        records = rejected_records if rejected_records is not None else _rejected_explanation_records(repo)
        for note, topic, digest, stored_pages in records:
            if (
                (topic == resolved["about_id"] and digest == page["sha"] and wanted_pages & stored_pages)
                or _same_rejected_claim(note, item)
            ):
                day = _receipt_day_for(root, [note.id])
                raise _item_refusal(
                    f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                    index, total, "study.save.rejected",
                )
    else:  # exercise
        task = task_identity(str(item["task"]))
        label = exercise_label(item.get("number"))
        place = item.get("place")
        exercises = exercise_records if exercise_records is not None else _exercise_records(repo)
        for note, provenance, stored_tasks in exercises:
            meta = note.meta
            if meta.get("state") != "deprecated" or meta.get("semantic_review") != "user-reviewed":
                continue
            for _item_label, item_task in stored_tasks:
                if item_task == task:
                    day = _receipt_day_for(root, [note.id])
                    raise _item_refusal(
                        f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                        index, total, "study.save.rejected",
                    )
            if (
                place is not None
                and provenance.get("place") == place
                and stored_tasks
                and stored_tasks[0][0] == label
            ):
                day = _receipt_day_for(root, [note.id])
                raise _item_refusal(
                    f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                    index, total, "study.save.rejected",
                )
        for record in private_records:
            if record.get("status") == "rejected" and _same_private_exercise(record, item):
                day = str(record.get("kept_on") or observations.today().isoformat())
                raise _item_refusal(
                    f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                    index, total, "study.save.rejected",
                )


def _is_his_guess(row: Mapping[str, object]) -> bool:
    return row.get("origin") == "aram" and str(row.get("context", "")).startswith("Guess: ")


def _takes_another_page(row: Mapping[str, object], binding: Mapping[str, object]) -> bool:
    """A second page strengthens a connection; his guess and what he pinned stay as they are."""
    return (
        row.get("status", "active") == "active"
        and row.get("pinned") is not True
        and not _is_his_guess(row)
        and not any(same_page(binding, old) for old in evidence_rows(row))
    )


def _check_page(
    root: Path, row: Mapping[str, object], name: str, binding: Mapping[str, object],
    index: int, total: int,
) -> None:
    """Refuse one page too many, and a page Aram took off this connection himself."""
    if len(evidence_rows(row)) >= MAX_EVIDENCE:
        raise _item_refusal(
            f"{name} has {MAX_EVIDENCE} pages already, more cannot be stored.",
            index, total, "study.save.exists-already",
        )
    state = fold_contribution_states(receipt_documents(root)).get(evidence_item_id(name, binding))
    if state is not None and state.get("state") == "rejected":
        raise _item_refusal(
            f"Aram threw this out on {_day(str(state.get('rejected_on') or '')[:10])}. "
            "It comes back only on his word.",
            index, total, "study.save.rejected",
        )


def _check_exists(
    root: Path, repo: Repo, item: Item, resolved: Resolved,
    index: int, total: int, seen: set[tuple[object, ...]], *,
    exercise_records: Sequence[tuple[Note, dict[str, object], list[tuple[str, str]]]] | None = None,
    private_records: Sequence[Mapping[str, object]] = (),
) -> None:
    kind = item["type"]
    if kind == "explanation":
        page = resolved["page_info"]
        wanted_pages = list(resolved["pages"])
        for note in repo.notes.values():
            meta = note.meta
            if meta.get("state") == "deprecated":
                continue
            binding = meta.get("material_analysis")
            if not isinstance(binding, dict):
                continue
            anchors = binding.get("anchors") if isinstance(binding.get("anchors"), list) else []
            anchor = anchors[0] if anchors and isinstance(anchors[0], dict) else {}
            raw_inspected = binding.get("inspected_range")
            inspected: dict[str, object] = cast(dict[str, object], raw_inspected) if isinstance(raw_inspected, dict) else {}
            raw_start, raw_end = inspected.get("start"), inspected.get("end")
            stored_pages = (
                list(range(raw_start, raw_end + 1))
                if type(raw_start) is int and type(raw_end) is int else []
            )
            if (
                meta.get("title") == item["title"]
                and anchor.get("topic") == resolved["about_id"]
                and anchor.get("purpose") == item["kind"]
                and str(binding.get("recorded_source_digest", "")) == page["sha"]
                and stored_pages == wanted_pages
            ):
                raise _item_refusal(
                    f'"{item["title"]}" exists already as {note.id}.',
                    index, total, "study.save.exists-already",
                )
        identity: tuple[object, ...] = (
            "explanation", resolved["about_id"], page["sha"],
            tuple(wanted_pages), item["kind"], item["title"],
        )
        if identity in seen:
            raise _item_refusal(
                f'"{item["title"]}" exists already.', index, total,
                "study.save.exists-already",
            )
        seen.add(identity)
    elif kind in ("connection", "guess"):
        name = f"{resolved['from_id']}.{item['kind']}.{resolved['to_id']}"
        for row in repo.relations:
            if (
                row.get("from") == resolved["from_id"]
                and row.get("type") == item["kind"]
                and row.get("to") == resolved["to_id"]
                and row.get("status", "active") == "active"
            ):
                if kind == "connection" and _takes_another_page(row, resolved["admission_binding"]):
                    _check_page(root, row, name, resolved["admission_binding"], index, total)
                    continue
                raise _item_refusal(
                    f"{name} exists already.", index, total, "study.save.exists-already",
                )
        identity = ("connection", resolved["from_id"], item["kind"], resolved["to_id"])
        if identity in seen:
            raise _item_refusal(
                f"{name} exists already.", index, total, "study.save.exists-already",
            )
        seen.add(identity)
    else:  # exercise
        task = task_identity(str(item["task"]))
        label = exercise_label(item.get("number"))
        place = item.get("place")
        records = exercise_records if exercise_records is not None else _exercise_records(repo)
        for note, provenance, stored_tasks in records:
            meta = note.meta
            if meta.get("state") == "deprecated":
                continue
            same_text = any(stored_task == task for _stored_label, stored_task in stored_tasks)
            same_place = (
                place is not None
                and provenance.get("place") == place
                and bool(stored_tasks)
                and stored_tasks[0][0] == label
            )
            if same_place or same_text:
                raise _item_refusal(
                    f"this exercise exists already as {note.id}.",
                    index, total, "study.save.exists-already",
                )
        for record in private_records:
            if record.get("status") == "active" and _same_private_exercise(record, item):
                raise _item_refusal(
                    f"this exercise exists already as {record.get('id')}.",
                    index, total, "study.save.exists-already",
                )
        identity = ("exercise", task, place, label)
        if identity in seen:
            raise _item_refusal("this exercise exists already.", index, total, "study.save.exists-already")
        seen.add(identity)


# --------------------------------------------------------------- write building


def _relation_registries(root: Path) -> dict[Path, RelationRegistry]:
    single = root / "knowledge" / "concept-relations.yaml"
    folder = root / "knowledge" / "concept-relations"
    paths = ([single] if single.exists() else []) + (
        sorted(folder.glob("*.yaml")) if folder.exists() else []
    )
    if single.exists() and len(paths) > 1:
        raise _refusal("both consolidated and partitioned relation files exist.", "study.save.relations")
    records: dict[Path, RelationRegistry] = {}
    for path in paths:
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeySafeLoader)
        except (OSError, yaml.YAMLError) as exc:
            raise _refusal(f"cannot read {path.relative_to(root).as_posix()}: {exc}", "study.save.relations") from exc
        if not isinstance(data, dict) or not isinstance(data.get("relations"), list):
            raise _refusal(f"{path.relative_to(root).as_posix()} is not a relation registry.", "study.save.relations")
        records[path] = cast(RelationRegistry, data)
    return records


def _domain_folder(repo: Repo, about_id: str, concept_id: str | None) -> str:
    if concept_id is not None and concept_id in repo.concepts:
        rec = repo.concepts[concept_id]
        topic_domains = resolve_topic_domains(repo)
        topics = rec.get("topics") if isinstance(rec.get("topics"), list) else []
        if topics:
            first = str(topics[0])
            doms = topic_domains.get(first, ())
            if doms:
                resolved = resolve_domain_id(doms[0])
                if resolved:
                    return resolved
        for raw in rec.get("domain_hints") or []:
            resolved = resolve_domain_id(raw)
            if resolved:
                return resolved
    return "cross-domain"


def _source_url(sha: str, page: int) -> str:
    return f"obsidian://learningos-material?sha256={sha}&page={page}"


def _format_also(
    resolver: MaterialResolver, repo: Repo, entry: str, index: int, total: int,
) -> str:
    if _HANDLE_RE.fullmatch(entry):
        match = _HANDLE_RE.fullmatch(entry)
        assert match is not None
        prefix = match.group(1)
        first = int(match.group(2))
        last = int(match.group(3) or match.group(2))
        if last < first:
            raise _item_refusal("a page range must run upward.", index, total, "study.save.bad-pages")
        info = _material_file_info(resolver, repo, prefix, last, None, index, total)
        label = _source_label(repo, info["owner"], info["material_path"])
        return f"{label}, {_locator(first, last)}"
    return entry


def _note_link(repo: Repo, place: str, path: Path) -> str:
    """A kept note as a link from ``path``; a page label stays as it is."""
    note = repo.notes.get(place)
    if note is None:
        return place
    target = Path(os.path.relpath(note.path, path.parent)).as_posix()
    return f"[{note.meta.get('title') or place}]({target})"


def _private_exercise_id(
    resolved: Resolved, item: Item, run_id: str, digest: str,
    taken: set[str],
) -> str:
    about_slug = _slug(
        str(resolved["about_id"]).removeprefix("concept-")
        .removeprefix("knowledge-").removeprefix("unit-")
    ) or "topic"
    label_slug = _slug(exercise_label(item.get("number"))) or "a1"
    base = (
        f"exercise-{about_slug[:30].strip('-')}-{label_slug}-"
        f"{run_id[-8:]}-{digest[:6]}"
    )
    candidate = base
    serial = 2
    while candidate in taken:
        candidate = f"{base}-{serial}"
        serial += 1
    taken.add(candidate)
    return candidate


def _private_exercise_record(
    exercise_id: str, item: Item, resolved: Resolved, run_id: str, today: str,
) -> dict[str, object]:
    return {
        "id": exercise_id,
        "about": resolved["about_id"],
        "task": item["task"],
        "solution": item.get("solution"),
        "solution_by": item.get("solution_by"),
        "origin": item["origin"],
        "place": item.get("place"),
        "number": item.get("number"),
        "kept_on": today,
        "run": run_id,
        "status": "active",
    }


def _validate_note_meta(root: Path, meta: dict[str, object], index: int | None, total: int) -> None:
    try:
        validate_contract(root, "note.schema.json", meta)
    except ContractValidationError as exc:
        raise _item_refusal(
            f"the note would be invalid: {exc}", index, total,
            "study.save.invalid-note",
        ) from exc


@register("study.save", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def study_save(ctx: OpContext, req: dict[str, object]) -> Result:
    """Keep 1 to 8 checked study items in one transaction (ADR-031)."""
    root = ctx.root
    request = current_gateway_request()
    metadata: dict[str, object] = {}
    if request is not None and request.ingress == INGRESS_STUDY_CHAT:
        delegation, digest = study_delegation(root)
        metadata["delegation_sha256"] = digest
        max_items = int(cast(int, delegation["max_operations"]))
    else:
        if request is not None and request.ingress != INGRESS_CLI:
            raise _refusal(WRONG_ENTRANCE, "study.save.wrong-entrance")
        if request is not None and request.channel != "codex":
            raise _refusal(WRONG_ENTRANCE, "study.save.wrong-entrance")
        max_items = MAX_ITEMS
    items_raw = req.get("items")
    if not isinstance(items_raw, list) or not 1 <= len(items_raw) <= max_items:
        raise _refusal(
            f"a save holds 1 to {max_items} items.", "study.save.bad-items",
        )
    total = len(items_raw)
    run_value = req.get("run")
    if run_value is None:
        run_id = f"run-{observations.today().strftime('%Y%m%d')}-{secrets.token_hex(4)}"
    elif isinstance(run_value, str) and _RUN_RE.fullmatch(run_value):
        run_id = run_value
    else:
        raise _refusal(
            "the run id must look like run-YYYYMMDD-xxxxxxxx.", "study.save.bad-run",
        )

    # 1. form
    items: list[Item] = [_validate_item_form(item, i + 1, total) for i, item in enumerate(items_raw)]

    # 1b. single-store boundary (M2-R11-R13): one request owns one store.
    has_private_items = any(_is_private_exercise(item) for item in items)
    has_canonical_items = any(not _is_private_exercise(item) for item in items)
    if has_private_items and has_canonical_items:
        raise _refusal(
            "a single study.save cannot mix private exercises with public notes or connections; "
            "save them in separate operations.",
            "study.save.mixed-store",
        )

    # 1c. exact replay for private-only study.save before duplicate checks.
    checking = ctx.invocation == "check"
    if has_private_items and not has_canonical_items and not checking and request is not None:
        try:
            prior = StudyStore(root).replay_operation(
                request.idempotency_key, intent_sha256=request.intent_sha256,
            )
        except StudyConflictError as exc:
            raise TransactionIdempotencyConflict(str(exc)) from exc
        except (StudyStoreError, OSError) as exc:
            raise _refusal(
                f"the private study folder could not be read: {exc}",
                "study.save.private-unreadable",
            ) from exc
        if prior is not None and isinstance(prior.get("response"), dict):
            replayed_payload = dict(cast(dict[str, object], prior["response"]))
            replayed_payload["replayed"] = True
            current_statuses = prior.get("current_statuses")
            if isinstance(current_statuses, dict):
                replayed_payload["current_statuses"] = dict(current_statuses)
            return Result(replayed_payload, private_writes=True)

    # 2. names resolved
    repo = ctx.repo()
    material = MaterialResolver(root, repo)
    topic_index = build_topic_index(repo.concepts)
    resolved_all: list[Resolved] = []
    for i, item in enumerate(items, 1):
        resolved: Resolved = {}
        kind = item["type"]
        if kind == "explanation":
            about_kind, about_id, concept_id = _resolve_about(item["about"], repo, topic_index, i, total)
            resolved["about_kind"] = about_kind
            resolved["about_id"] = about_id
            resolved["concept_id"] = concept_id
            also: list[tuple[str, str, str | None]] = []
            for word in item["also"]:
                also.append(_resolve_about(word, repo, topic_index, i, total, topics_only=True))
            resolved["also"] = also
        elif kind == "connection":
            _, from_id, _ = _resolve_about(item["from"], repo, topic_index, i, total, topics_only=True)
            _, to_id, _ = _resolve_about(item["to"], repo, topic_index, i, total, topics_only=True)
            resolved["from_id"] = from_id
            resolved["to_id"] = to_id
        elif kind == "guess":
            _, from_id, _ = _resolve_about(item["from"], repo, topic_index, i, total, topics_only=True)
            _, to_id, _ = _resolve_about(item["to"], repo, topic_index, i, total, topics_only=True)
            resolved["from_id"] = from_id
            resolved["to_id"] = to_id
        else:
            about_kind, about_id, concept_id = _resolve_about(item["about"], repo, topic_index, i, total)
            resolved["about_kind"] = about_kind
            resolved["about_id"] = about_id
            resolved["concept_id"] = concept_id
        resolved_all.append(resolved)

    # 3. pages exist
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        kind = item["type"]
        if kind == "explanation":
            seen_files: PageInfo | None = None
            pages: list[int] = []
            first_page: int | None = None
            for raw in item["pages"]:
                match = _HANDLE_RE.fullmatch(raw)
                if match is None:
                    raise _item_refusal(
                        f'"{raw}" is not a page handle like 0123456789ab:4.',
                        i, total, "study.save.bad-page-handle",
                    )
                first = int(match.group(2))
                last = int(match.group(3) or match.group(2))
                if last < first:
                    raise _item_refusal("a page range must run upward.", i, total, "study.save.bad-pages")
                info = _material_file_info(material, repo, match.group(1), first, last, i, total)
                if seen_files is None:
                    seen_files = info
                elif seen_files["sha"] != info["sha"]:
                    raise _item_refusal(
                        'an explanation rests on one file. Put the other pages under "also_used".',
                        i, total, "study.save.pages-two-files",
                    )
                for page in range(first, last + 1):
                    if page not in pages:
                        pages.append(page)
                if first_page is None:
                    first_page = first
            assert seen_files is not None and first_page is not None
            pages = sorted(set(pages))
            if pages != list(range(pages[0], pages[-1] + 1)):
                raise _item_refusal(
                    "an explanation rests on one continuous page range; cite a range "
                    "or put the other pages in a separate explanation.",
                    i, total, "study.save.pages-not-contiguous",
                )
            resolved["page_info"] = seen_files
            resolved["pages"] = pages
            resolved["start"] = pages[0]
            resolved["end"] = pages[-1]
            resolved["also_texts"] = [
                _format_also(material, repo, entry, i, total) for entry in item["also_used"]
            ]
        elif kind == "connection":
            match = _HANDLE_RE.fullmatch(item["page"])
            if match is None or match.group(3) is not None:
                raise _item_refusal(
                    f'"{item["page"]}" is not one page handle like 0123456789ab:4.',
                    i, total, "study.save.bad-page-handle",
                )
            page_num = int(match.group(2))
            info = _material_file_info(material, repo, match.group(1), page_num, None, i, total)
            resolved["page_info"] = info
            resolved["page_num"] = page_num

    # 4. quote on the page
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        if item["type"] != "connection":
            continue
        info = resolved["page_info"]
        page_num = resolved["page_num"]
        page_text = material.page_text(info["sha"], page_num)
        if not _readable(page_text):
            raise _item_refusal(
                f"pdf p. {page_num} has no readable text, so the quote cannot be checked. "
                "Say the connection in the chat.",
                i, total, "study.save.unreadable-quote-page",
            )
        if not quote_on_page(item["quote"], page_text):
            label = _source_label(repo, info["owner"], info["material_path"])
            raise _item_refusal(
                f"these words are not on pdf p. {page_num} of {label}. "
                "Open the page and copy them exactly.",
                i, total, "study.save.quote-not-on-page",
            )
        admission_binding: dict[str, object] = {
            "source_id": info["owner"],
            "material_relpath": info["material_relpath"],
            "file_sha256": info["sha"],
            "page": page_num,
            "quote": item["quote"],
        }
        problem = verified_binding(repo, admission_binding)
        if problem is not None:
            label = _source_label(repo, info["owner"], info["material_path"])
            raise _item_refusal(
                f"these words are not on pdf p. {page_num} of {label}. "
                "Open the page and copy them exactly.",
                i, total, "study.save.quote-not-on-page",
            )
        resolved["admission_binding"] = admission_binding

    # 5. thrown out before
    exercise_records = _exercise_records(repo)
    rejected_records = _rejected_explanation_records(repo)
    private_existing = (
        _private_exercise_records(root, "study.save.private-unreadable")
        if any(item["type"] == "exercise" for item in items) else []
    )
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        _check_rejected(
            root, repo, item, resolved, i, total,
            exercise_records=exercise_records, rejected_records=rejected_records,
            private_records=private_existing,
        )

    # 6. exists already
    seen: set[tuple[object, ...]] = set()
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        _check_exists(
            root, repo, item, resolved, i, total, seen,
            exercise_records=exercise_records, private_records=private_existing,
        )

    # 7. compared with what he has
    indexes: dict[str | None, PassageIndex] = {}
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        if item["type"] == "explanation":
            resolved["disagrees"] = _check_compared(
                repo, material, item, i, total, about=resolved["about_id"], indexes=indexes,
            )

    # 8. whole validation: an older error anywhere stops the save before writing.
    issues = validate(repo)
    errors = [issue for issue in issues if issue.severity == "E"]
    if errors:
        first_issue = errors[0]
        raise _refusal(
            f"the check found an older error in {first_issue.path or 'the repository'}: "
            f"{first_issue.message} Tell Aram; it cannot be repaired from here.",
            "study.save.older-error",
        )

    # Build one transaction.
    today = observations.today().isoformat()
    writes: dict[Path, bytes | str] = {}
    created: list[str] = []
    updated: list[str] = []
    run_items: list[dict[str, str]] = []
    note_results: list[dict[str, object]] = []
    private_results: list[dict[str, object]] = []
    connection_results: list[dict[str, object]] = []
    taken_notes: set[str] = set()
    taken_private: set[str] = set()
    planned_private: list[tuple[dict[str, object], dict[str, object], bool]] = []
    relations: dict[Path, RelationRegistry] | None = None
    touched_relation_files: set[Path] = set()
    for record in private_existing:
        record_id = record.get("id")
        if isinstance(record_id, str):
            taken_private.add(record_id)

    for item, resolved in zip(items, resolved_all, strict=True):
        kind = item["type"]
        if kind == "explanation":
            info = resolved["page_info"]
            about_id = resolved["about_id"]
            concept_ids: list[str] = []
            if resolved["concept_id"] is not None:
                concept_ids.append(resolved["concept_id"])
            for _k, _aid, cid in resolved["also"]:
                if cid is not None:
                    concept_ids.append(cid)
            concept_ids = list(dict.fromkeys(concept_ids))
            main_slug = about_id.removeprefix("concept-").removeprefix("knowledge-").removeprefix("unit-")
            title_slug = _slug(item["title"])
            prefix = f"note-{_slug(main_slug)}-{title_slug}" if title_slug else f"note-{_slug(main_slug)}"
            note_id, _ = _note_id(prefix[:60], repo, taken_notes)
            taken_notes.add(note_id)
            source_label = _source_label(repo, info["owner"], info["material_path"])
            page_texts = material.all_page_texts(info["sha"])
            words = note_form.page_words(page_texts, resolved["start"]) if resolved["start"] in page_texts else ""
            verified_all = bool(info["owner"])
            if verified_all:
                page_value, page_problem = verified_page(repo, {
                    "source_id": info["owner"],
                    "material_relpath": info["material_relpath"],
                    "file_sha256": info["sha"],
                    "page": resolved["pages"][0],
                })
                if page_problem is not None or page_value is None or not _readable(page_value):
                    verified_all = False
                else:
                    for page_number in resolved["pages"][1:]:
                        if not _readable(material.page_text(info["sha"], page_number)):
                            verified_all = False
                            break
            footer: dict[str, object] = {
                "source": source_label,
                "file": Path(info["material_relpath"]).name,
                "pages": resolved["pages"],
                "sha": info["sha"],
                "also": resolved["also_texts"],
                "words": words,
            }
            if not verified_all:
                first_text = material.page_text(info["sha"], resolved["start"])
                if info["owner"] and not _readable(first_text):
                    footer["checked_text"] = (
                        f"the page exists, its text cannot be read, {note_form.day(today)}, "
                        f"file version {info['sha'][:12]}"
                    )
                else:
                    footer["checked_text"] = "not checked by the program"
            folder = _domain_folder(repo, about_id, resolved["concept_id"])
            path = root / NOTES_PREFIX / folder / f"{note_id}.md"
            body_text = note_form.render(
                {
                    "title": item["title"],
                    "shows": item["shows"],
                    "needs": item["needs"],
                    "leaves_out": item["leaves_out"],
                    "disagrees": [
                        f"{_note_link(repo, place, path)}, {sentence}"
                        for place, sentence in resolved["disagrees"]
                    ],
                    "by": "the agent",
                    "date": today,
                },
                item["text"],
                footer,
            )
            body_bytes = body_text.encode("utf-8")
            binding: dict[str, object] = {
                "resolution": "resolved" if info["owner"] else "unresolved",
                "material": info["material_relpath"],
                "recorded_source_digest": info["sha"],
                "inspected_range": {"start": resolved["start"], "end": resolved["end"]},
                "anchors": [{
                    "topic": about_id,
                    "purpose": item["kind"],
                    "locator": _locator(resolved["start"], resolved["end"]),
                }],
                "frozen_input_sha256": hashlib.sha256(body_bytes).hexdigest(),
                "frozen_input_bytes": len(body_bytes),
            }
            if info["owner"]:
                binding["source_id"] = info["owner"]
            meta: dict[str, object] = {
                "id": note_id,
                "type": "note",
                "title": item["title"],
                "created": today,
                "role": "synthesis",
                "state": "rough",
                "authorship": "operator-drafted",
                "semantic_review": "unreviewed",
                "material_analysis": binding,
            }
            if concept_ids:
                meta["concepts"] = concept_ids
            _validate_note_meta(root, meta, None, 1)
            content = render_exact_note(meta, body_bytes)
            writes[path] = content
            created.append(note_id)
            run_items.append({"id": note_id, "sha256": hashlib.sha256(content).hexdigest()})
            note_results.append({
                "id": note_id,
                "title": item["title"],
                "type": "explanation",
                "concepts": concept_ids,
                "path": path.relative_to(root).as_posix(),
            })
        elif kind == "exercise":
            about_id = resolved["about_id"]
            label = exercise_label(item.get("number"))
            if _is_private_exercise(item):
                candidate = _private_exercise_record(
                    "exercise-pending", item, resolved, run_id, today,
                )
                digest = exercise_content_sha256(candidate)
                existing = next(
                    (
                        row for row in private_existing
                        if row.get("run") == run_id and row.get("sha256") == digest
                    ),
                    None,
                )
                if existing is not None:
                    exercise_id = str(existing["id"])
                    record = existing
                    is_new = False
                else:
                    exercise_id = _private_exercise_id(
                        resolved, item, run_id, digest, taken_private,
                    )
                    record = _private_exercise_record(
                        exercise_id, item, resolved, run_id, today,
                    )
                    is_new = True
                title = exercise_title(item.get("number"), item["task"])
                private_row: dict[str, object] = {
                    "id": exercise_id,
                    "title": title,
                    "type": "exercise",
                    "role": "exercise-bank",
                    "private": True,
                    "label": label,
                    "about": about_id,
                    "task": item["task"],
                    "concepts": (
                        [resolved["concept_id"]]
                        if resolved["concept_id"] is not None else []
                    ),
                }
                note_results.append(private_row)
                private_results.append(private_row)
                planned_private.append((record, private_row, is_new))
                continue
            about_label = names(repo.concepts[resolved["concept_id"]])[0] if resolved["concept_id"] else about_id
            prefix = f"note-exercise-{_slug(about_id.removeprefix('concept-'))}-{_slug(label)}"
            note_id, _ = _note_id(prefix[:60], repo, taken_notes)
            taken_notes.add(note_id)
            title = f"Exercise {label}: {about_label}"
            if len(title) > 60:
                title = title[:59].rstrip() + "…"
            marker = exercise_marker(
                about=about_id, place=item.get("place"),
                origin=item.get("origin"), solution_by=item.get("solution_by"),
            )
            body_text = note_form.render_exercise(
                label, item["task"], item.get("solution"),
                item.get("solution_by"), marker,
            )
            body_bytes = body_text.encode("utf-8")
            origin = item.get("origin")
            solution_by = item.get("solution_by")
            authorship = (
                "user" if origin == "aram" and solution_by in (None, "aram")
                else "mixed" if origin == "aram"
                else "operator-drafted"
            )
            meta = {
                "id": note_id,
                "type": "note",
                "title": title,
                "created": today,
                "role": "exercise-bank",
                "state": "rough",
                "authorship": authorship,
                "semantic_review": "unreviewed",
            }
            if resolved["concept_id"] is not None:
                meta["concepts"] = [resolved["concept_id"]]
            _validate_note_meta(root, meta, None, 1)
            folder = _domain_folder(repo, about_id, resolved["concept_id"])
            path = root / NOTES_PREFIX / folder / f"{note_id}.md"
            content = render_exact_note(meta, body_bytes)
            writes[path] = content
            created.append(note_id)
            run_items.append({"id": note_id, "sha256": hashlib.sha256(content).hexdigest()})
            note_results.append({
                "id": note_id,
                "title": title,
                "type": "exercise",
                "role": "exercise-bank",
                "path": path.relative_to(root).as_posix(),
            })
        else:
            if relations is None:
                relations = _relation_registries(root)
            from_id = resolved["from_id"]
            to_id = resolved["to_id"]
            name = f"{from_id}.{item['kind']}.{to_id}"
            if kind == "connection":
                info = resolved["page_info"]
                evidence_binding: EvidenceBinding = {
                    "source_id": cast(str, info["owner"]),
                    "material_relpath": info["material_relpath"],
                    "file_sha256": info["sha"],
                    "page": resolved["page_num"],
                    "quote": item["quote"],
                }
                problem = verified_binding(repo, evidence_binding)
                if problem is not None:
                    label = _source_label(repo, info["owner"], info["material_path"])
                    raise _item_refusal(
                        f"these words are not on pdf p. {resolved['page_num']} of {label}. "
                        "Open the page and copy them exactly.",
                        None, 1, "study.save.quote-not-on-page",
                    )
                row: dict[str, object] = dict(connection_row(
                    from_id, item["kind"], to_id, item["reason"],
                    cast(str, info["owner"]), [evidence_binding],
                ))
            else:
                row = dict(guess_row(from_id, item["kind"], to_id, item["reason"]))
            target_path: Path | None = None
            target_index: int | None = None
            for path, data in relations.items():
                row_list = data.get("relations") or []
                for index_row, old in enumerate(row_list):
                    if (
                        isinstance(old, dict)
                        and old.get("from") == from_id
                        and old.get("type") == item["kind"]
                        and old.get("to") == to_id
                    ):
                        target_path, target_index = path, index_row
                        break
                if target_path is not None:
                    break
            kept_id, kept_row = name, row
            if target_path is not None and target_index is not None:
                old = relations[target_path]["relations"][target_index]
                if old.get("status", "active") == "retracted":
                    relations[target_path]["relations"][target_index] = row
                    touched_relation_files.add(target_path)
                elif kind == "connection" and _takes_another_page(old, evidence_binding):
                    relations[target_path]["relations"][target_index] = strengthened_row(
                        old, evidence_binding,
                    )
                    touched_relation_files.add(target_path)
                    # The page is what this run added, so the page is what it can take back.
                    kept_id, kept_row = evidence_item_id(name, evidence_binding), dict(evidence_binding)
                else:
                    raise _item_refusal(
                        f"{name} exists already.", None, 1, "study.save.exists-already",
                    )
            else:
                single = root / "knowledge" / "concept-relations.yaml"
                relation_folder = root / "knowledge" / "concept-relations"
                if single in relations:
                    chosen = single
                elif relation_folder.is_dir() and any(p.parent == relation_folder for p in relations):
                    chosen = sorted(p for p in relations if p.parent == relation_folder)[0]
                else:
                    chosen = single
                    relations.setdefault(chosen, {"relations": []})
                relations[chosen]["relations"].append(row)
                touched_relation_files.add(chosen)
            run_items.append({"id": kept_id, "sha256": _connection_fingerprint(kept_row)})
            connection_results.append({
                "id": kept_id,
                "from": from_id,
                "type": item["kind"],
                "to": to_id,
                "origin": row.get("origin"),
                **({"one_more_page_for": name} if kept_id != name else {}),
            })
            if kept_id not in created:
                created.append(kept_id)

    if relations is not None and touched_relation_files:
        for path in touched_relation_files:
            writes[path] = yaml.safe_dump(
                relations[path], sort_keys=False, allow_unicode=True,
            )
    if updated:
        metadata["updated_ids"] = sorted(set(updated))
    metadata["created_ids"] = created
    metadata["run"] = {"id": run_id, "items": run_items}

    try:
        expected_revisions = parse_expected_revisions(
            cast(Sequence[str] | None, req.get("expected_revision"))
        )
    except ValueError as exc:
        raise _refusal(str(exc), "study.save.bad-expected-revision") from exc

    artifact_ids: list[str] = []
    if request is not None:
        artifact_ids.append(request_artifact_id("study.save", request.idempotency_key))
    else:
        artifact_ids.append("study:save")
    artifact_ids.extend(run_items[i]["id"] for i in range(len(run_items)))
    if connection_results and RELATION_ARTIFACT not in artifact_ids:
        artifact_ids.append(RELATION_ARTIFACT)

    response_created = list(created)
    for record, row, _is_new in planned_private:
        exercise_id = str(record["id"])
        row["id"] = exercise_id
        if exercise_id not in response_created:
            response_created.append(exercise_id)

    private_only = bool(planned_private) and not writes
    payload: dict[str, object] = {
        "ok": True,
        "run_id": run_id,
        "created_ids": response_created,
        "updated_ids": metadata.get("updated_ids", []),
        "notes": note_results,
        "private_exercises": private_results,
        "private_only": private_only,
        "connections": connection_results,
    }

    private_applied = False
    if planned_private and not checking and request is not None:
        store = StudyStore(root)
        to_write = [record for record, _row, is_new in planned_private if is_new]
        if to_write:
            try:
                saved_rows, was_replayed = store.save_exercises_batch(
                    to_write,
                    op_id=request.idempotency_key,
                    intent_sha256=request.intent_sha256,
                    create_only=True,
                    response_payload=payload,
                )
            except StudyConflictError as exc:
                raise TransactionIdempotencyConflict(str(exc)) from exc
            except StudyUncertainError as exc:
                raise _refusal(
                    f"the private study save outcome is uncertain: {exc}",
                    "study.save.private-uncertain",
                ) from exc
            except (StudyExerciseExistsError, StudyStoreError, OSError) as exc:
                raise _refusal(
                    f"the private study folder could not be written: {exc}",
                    "study.save.private-refused",
                ) from exc
            saved_by_id = {str(item["id"]): item for item in saved_rows}
            for record, row, is_new in planned_private:
                if is_new and str(record["id"]) in saved_by_id:
                    row["id"] = str(saved_by_id[str(record["id"])]["id"])
            if was_replayed:
                payload["replayed"] = True
        private_applied = True

    if checking or writes or request is None or not private_applied:
        return Result(
            payload,
            proposal=TransactionProposal(
                capability="study.save",
                writes=writes,
                artifact_ids=artifact_ids,
                expected_revisions=expected_revisions,
                metadata=metadata,
            ),
            private_writes=bool(private_applied),
        )
    return Result(payload, private_writes=True)


# ------------------------------------------------------ take-back and kept list


def receipt_documents(root: Path) -> list[dict[str, object]]:
    from learning_os.store.receipt_chain import committed_receipts, load_receipts

    loaded, _malformed = load_receipts(root)
    committed, _skipped = committed_receipts(loaded)
    return [dict(row) for row in committed]


def _connection_fingerprint(row: Mapping[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(dict(row), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _find_connection_in(
    registries: Mapping[Path, RelationRegistry], name: str,
) -> tuple[Path, int, dict[str, object]] | None:
    parts = name.split(".")
    if len(parts) != 3:
        return None
    from_id, kind, to_id = parts
    for path, data in registries.items():
        for index, row in enumerate(data["relations"]):
            if (
                row.get("from") == from_id
                and row.get("type") == kind
                and row.get("to") == to_id
            ):
                return path, index, row
    return None


def _find_connection(
    root: Path, name: str,
) -> tuple[dict[Path, RelationRegistry], Path, int, dict[str, object]] | None:
    registries = _relation_registries(root)
    found = _find_connection_in(registries, name)
    if found is None:
        return None
    path, index, row = found
    return registries, path, index, row


def _local_day_time(iso: str) -> tuple[str, str]:
    try:
        if "T" not in iso:  # a private exercise records its day, not its minute
            return note_form.day(_dt.date.fromisoformat(iso).isoformat()), ""
        moment = _dt.datetime.fromisoformat(iso).astimezone()
    except ValueError:
        return iso[:10], ""
    return note_form.day(moment.date().isoformat()), moment.strftime("%H:%M")


def _note_file_sha(note: Note) -> str | None:
    try:
        return hashlib.sha256(note.path.read_bytes()).hexdigest()
    except OSError:
        return None


def _exercise_history_state(
    root: Path, repo: Repo, note: Note,
) -> tuple[str, str | None]:
    """Protected / unprotected / unknown protection for one exercise note.

    Reuses the practice verification sidecar first, then the authoritative
    learner observation/stage-result readers for recorded attempts.  Any
    failure to read history returns unknown so callers preserve the item.
    """
    if note.meta.get("role") != "exercise-bank":
        return "unprotected", None
    state, why = note_protection(repo, note)
    if state != "unprotected":
        return state, why
    try:
        from learning_os.derive.learning_runtime import (
            collect_requirements,
            read_observations,
            read_stage_results,
        )
        from learning_os.domain.practice import extract_items

        extracted = extract_items(note.id, "exercise-bank", note.body or "")
        rows = read_stage_results(repo)
        observations = read_observations(repo, collect_requirements(repo))
    except Exception:  # noqa: BLE001 - unknown history must preserve
        return "unknown", "learner history unavailable"
    labels = [item.item_id for item in extracted.items]
    labels.extend(item.label for item in extracted.items)
    labels.append(note.id)
    for row in [*rows, *observations]:
        activity = " ".join(
            str(row.get(key) or "") for key in ("activity", "note", "unit", "stage")
        )
        if any(identifier and identifier in activity for identifier in labels):
            return "protected", "attempted"
    return "unprotected", None


def _page_state(
    registries: Mapping[Path, RelationRegistry], receipts: Sequence[dict[str, object]],
    source_receipt: Mapping[str, object], name: str, item_id: str, fingerprint: object,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """The same for one page a run added to a connection that was already there."""
    found = _find_connection_in(registries, name)
    if found is None:
        return None, {"id": item_id, "reason": "the connection is missing"}
    path, _index, row = found
    descriptor: dict[str, object] = {"kind": "page", "path": path, "row": row, "name": name}
    if row.get("pinned") is True:
        return descriptor, {"id": item_id, "reason": "pinned", "date": None}
    page = next(
        (old for old in evidence_rows(row) if evidence_item_id(name, old) == item_id), None,
    )
    if (
        page is None or row.get("status", "active") != "active"
        or _connection_fingerprint(page) != fingerprint
    ):
        later = _later_change(receipts, dict(source_receipt), item_id, None)
        return descriptor, {
            "id": item_id, "reason": "changed",
            "date": later[:10] if later else observations.today().isoformat(),
        }
    return descriptor, None


def _effective_baseline_for_save(
    receipts: Sequence[dict[str, object]],
    source_receipt: Mapping[str, object],
    item_id: str,
    fingerprint: object,
    note_relative: str | None,
    *,
    action: str = "take-back",
) -> tuple[Mapping[str, object], object]:
    """Return the baseline (receipt, fingerprint) for checking untouchedness.

    A prior ``take-back`` followed by ``restore`` returns an untouched item to
    its active state, so later take-back or rejection checks against the restore
    receipt instead of mistaking the take-back/restore pair for an external edit.
    An item that was explicitly rejected and then restored stays protected from
    plain run take-back, while an explicit ``reject`` may also finalize an
    untouched taken-back item.
    """
    source_id = str(source_receipt.get("id", ""))
    after: list[dict[str, object]] = []
    for receipt in receipts:
        if str(receipt.get("id", "")) <= source_id:
            continue
        writes = receipt.get("writes")
        writes_path = (
            note_relative is not None
            and isinstance(writes, list)
            and any(isinstance(row, dict) and row.get("path") == note_relative for row in writes)
        )
        if item_id in _receipt_ids(receipt) or writes_path:
            after.append(receipt)
    if not after:
        return source_receipt, fingerprint
    if any(r.get("capability") != "study.take-back" for r in after):
        return source_receipt, fingerprint
    actions = [study_action(r) for r in after]
    last = after[-1]
    last_action = actions[-1]
    if last_action == "restore":
        if action != "reject" and "reject" in actions[:-1]:
            return source_receipt, fingerprint
        last_fp = next(
            (item.get("sha256") for item in _receipt_run_items(last) if item.get("id") == item_id),
            None,
        )
        if last_fp is not None:
            return last, last_fp
    elif action == "reject" and last_action == "take-back":
        last_fp = next(
            (item.get("sha256") for item in _receipt_run_items(last) if item.get("id") == item_id),
            None,
        )
        if last_fp is not None:
            return last, last_fp
    return source_receipt, fingerprint


def _item_state_for_save(
    root: Path, repo: Repo, receipts: Sequence[dict[str, object]],
    source_receipt: Mapping[str, object], item_id: str, fingerprint: object,
    relation_registries: Mapping[Path, RelationRegistry] | None = None,
    *,
    action: str = "take-back",
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return (current descriptor, stay reason) for one saved item."""
    if item_id.startswith("note-"):
        note = repo.notes.get(item_id)
        if note is None:
            return None, {"id": item_id, "reason": "the note is missing"}
        relative = note.path.relative_to(root).as_posix()
        source_receipt, fingerprint = _effective_baseline_for_save(
            receipts, source_receipt, item_id, fingerprint, relative, action=action,
        )
        current = _note_file_sha(note)
        if current != fingerprint:
            try:
                changed = _dt.date.fromtimestamp(note.path.stat().st_mtime).isoformat()
            except OSError:
                changed = observations.today().isoformat()
            return {"kind": "note", "note": note, "relative": relative}, {
                "id": item_id, "reason": "changed", "date": changed,
                "title": str(note.meta.get("title") or item_id),
            }
        later = _later_change(receipts, dict(source_receipt), item_id, relative)
        if later is not None:
            return {"kind": "note", "note": note, "relative": relative}, {
                "id": item_id, "reason": "changed", "date": later[:10],
                "title": str(note.meta.get("title") or item_id),
            }
        protection, why = _exercise_history_state(root, repo, note)
        if protection == "protected":
            return {"kind": "note", "note": note, "relative": relative}, {
                "id": item_id, "reason": "solved", "date": None,
            }
        if protection == "unknown":
            return {"kind": "note", "note": note, "relative": relative}, {
                "id": item_id, "reason": "unknown", "date": None,
            }
        return {"kind": "note", "note": note, "relative": relative}, None
    registries = relation_registries if relation_registries is not None else _relation_registries(root)
    strengthened = connection_of_evidence_item(item_id)
    if strengthened is not None:
        return _page_state(registries, receipts, source_receipt, strengthened, item_id, fingerprint)
    source_receipt, fingerprint = _effective_baseline_for_save(
        receipts, source_receipt, item_id, fingerprint, None, action=action,
    )
    found = _find_connection_in(registries, item_id)
    if found is None:
        parts = item_id.split(".")
        if len(parts) == 3:
            from_id, _kind, to_id = parts
            candidates = []
            for candidate_path, data in registries.items():
                for candidate_index, candidate in enumerate(data["relations"]):
                    if candidate.get("from") == from_id and candidate.get("to") == to_id:
                        candidates.append((candidate_path, candidate_index, candidate))
            if len(candidates) == 1:
                candidate_path, candidate_index, candidate = candidates[0]
                later = _later_change(receipts, dict(source_receipt), item_id, None)
                try:
                    changed = _dt.date.fromtimestamp(candidate_path.stat().st_mtime).isoformat()
                except OSError:
                    changed = observations.today().isoformat()
                return None, {
                    "id": item_id, "reason": "changed",
                    "date": later[:10] if later else changed,
                }
        return None, {"id": item_id, "reason": "the connection is missing"}
    path, _index, row = found
    if _is_his_guess(row):
        return {"kind": "connection", "path": path, "row": row}, {
            "id": item_id, "reason": "guess", "date": None,
        }
    if _connection_fingerprint(row) != fingerprint:
        later = _later_change(receipts, dict(source_receipt), item_id, None)
        try:
            changed = _dt.date.fromtimestamp(path.stat().st_mtime).isoformat()
        except OSError:
            changed = observations.today().isoformat()
        return {"kind": "connection", "path": path, "row": row}, {
            "id": item_id, "reason": "changed", "date": later[:10] if later else changed,
        }
    later = _later_change(receipts, dict(source_receipt), item_id, None)
    if later is not None:
        return {"kind": "connection", "path": path, "row": row}, {
            "id": item_id, "reason": "changed", "date": later[:10],
        }
    return {"kind": "connection", "path": path, "row": row}, None


def _write_note_state(root: Path, note: Note, *, state: str, semantic_review: str) -> bytes:
    from learning_os.app.handlers._shared import rewrite_frontmatter
    from learning_os.store.loader import parse_frontmatter

    original = note.path.read_bytes()
    meta, _body = parse_frontmatter(original.decode("utf-8"), note.path)
    meta["state"] = state
    meta["semantic_review"] = semantic_review
    return rewrite_frontmatter(meta, original)


def _relation_write(path: Path, registry: RelationRegistry) -> str:
    return yaml.safe_dump(registry, sort_keys=False, allow_unicode=True)


def _takeback_targets(
    root: Path, req: dict[str, object], receipts: Sequence[dict[str, object]],
    private_records: Mapping[str, dict[str, object]],
) -> tuple[list[tuple[str, object, Mapping[str, object] | None]], bool]:
    """Resolve the run or IDs into (item id, fingerprint, source receipt)."""
    run_value = req.get("run")
    ids_value = req.get("ids")
    if (run_value is None) == (ids_value is None):
        raise _refusal(
            "study.take-back needs a run or single item IDs; it is not a listing.",
            "study.take-back.bad-target",
        )
    if run_value is not None:
        if not isinstance(run_value, str) or not _RUN_RE.fullmatch(run_value):
            raise _refusal("the run id must look like run-YYYYMMDD-xxxxxxxx.", "study.take-back.bad-run")
        matching = [
            receipt for receipt in receipts
            if (receipt_run(receipt) or {}).get("id") == run_value
        ]
        private_matching = [
            record for record in private_records.values()
            if record.get("run") == run_value
        ]
        if not matching and not private_matching:
            raise _refusal(f'no kept run has the ID "{run_value}".', "study.take-back.unknown-run")
        is_takeback_run = any(receipt.get("capability") == "study.take-back" for receipt in matching)
        targets: list[tuple[str, object, Mapping[str, object] | None]] = []
        seen: set[str] = set()
        for receipt in matching:
            for item in _receipt_run_items(receipt):
                item_id = item.get("id")
                if not isinstance(item_id, str) or item_id in seen:
                    continue
                seen.add(item_id)
                targets.append((item_id, item.get("sha256"), receipt))
        for record in sorted(private_matching, key=lambda row: str(row.get("id") or "")):
            item_id = record.get("id")
            if not isinstance(item_id, str) or item_id in seen:
                continue
            seen.add(item_id)
            targets.append((item_id, record.get("sha256"), None))
        return targets, is_takeback_run
    if not isinstance(ids_value, list) or not ids_value or any(
        not isinstance(item, str) or not item.strip() for item in ids_value
    ):
        raise _refusal("ids must be a non-empty list of item IDs.", "study.take-back.bad-ids")
    targets = []
    for raw_id in dict.fromkeys(value.strip() for value in ids_value):
        item_id = raw_id.strip()
        matches: list[tuple[str, object, Mapping[str, object] | None]] = []
        for receipt in reversed(receipts):
            # A reversal is not a new grant of ownership. Resolve the last save,
            # then apply the same intervening-edit checks used for a whole run.
            if receipt.get("capability") != "study.save":
                continue
            for item in _receipt_run_items(receipt):
                if item.get("id") == item_id:
                    matches.append((item_id, item.get("sha256"), receipt))
                    break
            if matches:
                break
        if not matches and item_id in private_records:
            matches.append((item_id, private_records[item_id].get("sha256"), None))
        if not matches:
            raise _refusal(f'no kept item has the ID "{item_id}".', "study.take-back.unknown-item")
        targets.append(matches[0])
    return targets, False


def _takeback_action_name(req: dict[str, object], target_is_takeback: bool) -> str:
    rejected = req.get("rejected") is True
    restore = req.get("restore") is True
    if rejected and restore:
        raise _refusal("choose either rejected or restore, not both.", "study.take-back.bad-action")
    if restore or target_is_takeback:
        return "restore"
    if rejected:
        return "reject"
    return "take-back"


@register("study.take-back", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def study_take_back(ctx: OpContext, req: dict[str, object]) -> Result:
    """Take back, reject or bring back saved study items in one transaction."""
    root = ctx.root
    request = current_gateway_request()
    metadata: dict[str, object] = {}
    if request is not None and request.ingress == INGRESS_STUDY_CHAT:
        _delegation, digest = study_delegation(root)
        metadata["delegation_sha256"] = digest
    else:
        if request is not None and request.ingress != INGRESS_CLI:
            raise _refusal(
                "study.take-back is only open to the study chat. In a work session use "
                "note.revise or concept.relations.change.",
                "study.take-back.wrong-entrance",
            )
        if request is not None and request.channel != "codex":
            raise _refusal(
                "study.take-back is only open to the study chat. In a work session use "
                "note.revise or concept.relations.change.",
                "study.take-back.wrong-entrance",
            )
    checking = ctx.invocation == "check"
    if not checking and request is not None:
        try:
            prior = StudyStore(root).replay_operation(
                request.idempotency_key, intent_sha256=request.intent_sha256,
            )
        except StudyConflictError as exc:
            raise TransactionIdempotencyConflict(str(exc)) from exc
        except (StudyStoreError, OSError) as exc:
            raise _refusal(
                f"the private study folder could not be read: {exc}",
                "study.take-back.private-unreadable",
            ) from exc
        if prior is not None and isinstance(prior.get("response"), dict):
            replayed_payload = dict(cast(dict[str, object], prior["response"]))
            replayed_payload["replayed"] = True
            current_statuses = prior.get("current_statuses")
            if isinstance(current_statuses, dict):
                replayed_payload["current_statuses"] = dict(current_statuses)
            return Result(replayed_payload, private_writes=True)
    receipts = receipt_documents(root)
    private_records = {
        str(record["id"]): record
        for record in _private_exercise_records(root, "study.take-back.private-unreadable")
    }
    targets, target_is_takeback = _takeback_targets(root, req, receipts, private_records)
    has_private_targets = any(item_id in private_records for item_id, _fp, _src in targets)
    has_canonical_targets = any(item_id not in private_records for item_id, _fp, _src in targets)
    if has_private_targets and has_canonical_targets:
        raise _refusal(
            "a single study.take-back cannot mix private exercises with public notes or connections; "
            "take them back in separate operations.",
            "study.take-back.mixed-store",
        )
    action = _takeback_action_name(req, target_is_takeback)
    repo = ctx.repo()
    folded = fold_contribution_states(receipts)
    writes: dict[Path, bytes | str] = {}
    changed: list[str] = []
    stay_list: list[dict[str, object]] = []
    private_changes: list[tuple[str, str]] = []
    run_items: list[dict[str, str]] = []
    relation_registries: dict[Path, RelationRegistry] | None = None
    if any(not item_id.startswith("note-") for item_id, _fp, _src in targets):
        relation_registries = _relation_registries(root)
    touched_relation_files: set[Path] = set()
    note_results: list[dict[str, object]] = []

    # Pages first: without its later page a connection is again what its own run saved.
    targets.sort(key=lambda target: connection_of_evidence_item(target[0]) is None)
    page_stays = False
    for item_id, fingerprint, source_receipt in targets:
        if action == "restore" and connection_of_evidence_item(item_id) is not None:
            page_stays = True
            stay_list.append({
                "id": item_id, "reason": "save the connection with this page again", "date": None,
            })
            continue
        if item_id in private_records:
            record = private_records[item_id]
            status = str(record.get("status") or "active")
            if action == "restore":
                if status == "active":
                    stay_list.append({"id": item_id, "reason": "not taken back", "date": None})
                    continue
                new_status = "active"
            elif action == "reject":
                if status == "rejected":
                    stay_list.append({"id": item_id, "reason": "rejected", "date": None})
                    continue
                new_status = "rejected"
            else:
                if status == "withdrawn":
                    stay_list.append({"id": item_id, "reason": "not taken back", "date": None})
                    continue
                if status == "rejected":
                    stay_list.append({"id": item_id, "reason": "rejected", "date": None})
                    continue
                new_status = "withdrawn"
            private_changes.append((item_id, new_status))
            changed.append(item_id)
            continue
        if action == "restore":
            state = folded.get(item_id)
            if state is None or state.get("state") == "active":
                stay_list.append({"id": item_id, "reason": "not taken back", "date": None})
                continue
            takers = [
                receipt for receipt in receipts
                if receipt.get("capability") == "study.take-back"
                and item_id in _receipt_ids(receipt)
                and study_action(receipt) in ("take-back", "reject")
            ]
            if not takers:
                stay_list.append({"id": item_id, "reason": "not taken back", "date": None})
                continue
            taker = takers[-1]
            taker_fp = next(
                (item.get("sha256") for item in _receipt_run_items(taker) if item.get("id") == item_id),
                None,
            )
            if item_id.startswith("note-"):
                note = repo.notes.get(item_id)
                if note is None:
                    stay_list.append({"id": item_id, "reason": "missing", "date": None})
                    continue
                relative = note.path.relative_to(root).as_posix()
                current = _note_file_sha(note)
                later = _later_change(receipts, taker, item_id, relative)
                if taker_fp is None or current != taker_fp or later is not None:
                    date = later[:10] if later else _dt.date.fromtimestamp(note.path.stat().st_mtime).isoformat()
                    stay_list.append({"id": item_id, "reason": "changed", "date": date})
                    continue
                content = _write_note_state(root, note, state="rough", semantic_review="unreviewed")
                writes[note.path] = content
                changed.append(item_id)
                run_items.append({"id": item_id, "sha256": hashlib.sha256(content).hexdigest()})
                note_results.append({"id": item_id, "title": note.meta.get("title", item_id)})
            else:
                if relation_registries is None:
                    relation_registries = _relation_registries(root)
                found = _find_connection_in(relation_registries, item_id)
                if found is None:
                    stay_list.append({"id": item_id, "reason": "missing", "date": None})
                    continue
                path, index, row = found
                if _is_his_guess(row):
                    stay_list.append({"id": item_id, "reason": "guess", "date": None})
                    continue
                later = _later_change(receipts, taker, item_id, None)
                current_fp = _connection_fingerprint(row)
                if taker_fp is None or current_fp != taker_fp or later is not None:
                    date = later[:10] if later else _dt.date.fromtimestamp(path.stat().st_mtime).isoformat()
                    stay_list.append({"id": item_id, "reason": "changed", "date": date})
                    continue
                restored = restored_row(row)
                relation_registries[path]["relations"][index] = restored
                touched_relation_files.add(path)
                changed.append(item_id)
                run_items.append({"id": item_id, "sha256": _connection_fingerprint(restored)})
            continue

        assert source_receipt is not None
        lifecycle = folded.get(item_id, {}).get("state")
        if lifecycle == "rejected" or (lifecycle == "taken-back" and action != "reject"):
            stay_list.append({"id": item_id, "reason": str(lifecycle), "date": None})
            continue
        descriptor, stay = _item_state_for_save(
            root, repo, receipts, source_receipt, item_id, fingerprint,
            relation_registries=relation_registries, action=action,
        )
        if stay is not None:
            stay_list.append(stay)
            continue
        if descriptor is None:
            continue
        if descriptor["kind"] == "note":
            note = cast(Note, descriptor["note"])
            content = _write_note_state(
                root, note,
                state="deprecated",
                semantic_review="user-reviewed" if action == "reject" else str(
                    note.meta.get("semantic_review") or "unreviewed"
                ),
            )
            writes[note.path] = content
            changed.append(item_id)
            run_items.append({"id": item_id, "sha256": hashlib.sha256(content).hexdigest()})
            note_results.append({"id": item_id, "title": note.meta.get("title", item_id)})
        else:
            if relation_registries is None:
                relation_registries = _relation_registries(root)
            path = cast(Path, descriptor["path"])
            row = cast(dict[str, object], descriptor["row"])
            for index, existing in enumerate(relation_registries[path]["relations"]):
                if (
                    existing.get("from") == row.get("from")
                    and existing.get("type") == row.get("type")
                    and existing.get("to") == row.get("to")
                ):
                    new_row = (
                        without_page(row, str(descriptor["name"]), item_id)
                        if descriptor["kind"] == "page" else withdrawn_row(row, action)
                    )
                    relation_registries[path]["relations"][index] = new_row
                    touched_relation_files.add(path)
                    changed.append(item_id)
                    run_items.append({
                        "id": item_id,
                        "sha256": (
                            str(fingerprint) if descriptor["kind"] == "page"
                            else _connection_fingerprint(new_row)
                        ),
                    })
                    break

    if relation_registries is not None:
        for path in touched_relation_files:
            writes[path] = _relation_write(path, relation_registries[path])
    if not writes and not private_changes and page_stays:
        raise _refusal(
            "a page that was taken off a connection does not come back by itself. "
            "Save the connection with that page again.",
            "study.take-back.nothing",
        )
    if not writes and not private_changes:
        details: list[str] = []
        for stay in stay_list:
            sid = str(stay.get("id") or "")
            label = str(stay.get("title") or kept_label(repo, sid).get("title") or sid)
            reason = str(stay.get("reason") or "")
            date_raw = stay.get("date")
            date_text = _day(str(date_raw)[:10]) if isinstance(date_raw, str) and len(date_raw) >= 10 else ""
            if reason == "changed":
                details.append(f"{label} was changed by you on {date_text}" if date_text else f"{label} was changed by you")
            elif reason == "solved":
                details.append(f"{label} has a solved or verified task")
            elif reason == "pinned":
                details.append(f"{label} is pinned")
            elif reason == "guess":
                details.append(f"{label} is your guess")
            elif reason == "unknown":
                details.append(f"{label} has unavailable learner history")
            elif reason == "rejected":
                details.append(f"{label} was already thrown out")
            elif reason == "not taken back":
                details.append(f"{label} is not taken back")
            elif reason:
                details.append(f"{label} ({reason})")
        if details:
            raise _refusal(f"nothing to take back: {'; '.join(details)}.", "study.take-back.nothing")
        raise _refusal("nothing to take back: every item stays.", "study.take-back.nothing")
    run_id_raw = req.get("run_id")
    if run_id_raw is None:
        run_id = f"run-{observations.today().strftime('%Y%m%d')}-{secrets.token_hex(4)}"
    elif isinstance(run_id_raw, str) and _RUN_RE.fullmatch(run_id_raw):
        run_id = run_id_raw
    else:
        raise _refusal("run_id must look like run-YYYYMMDD-xxxxxxxx.", "study.take-back.bad-run-id")
    metadata["run"] = {"id": run_id, "items": run_items}
    metadata["created_ids"] = []
    metadata["updated_ids"] = sorted({str(item["id"]) for item in run_items})
    metadata["study_action"] = action
    try:
        expected_revisions = parse_expected_revisions(
            cast(Sequence[str] | None, req.get("expected_revision"))
        )
    except ValueError as exc:
        raise _refusal(str(exc), "study.take-back.bad-expected-revision") from exc
    artifact_ids: list[str] = []
    if request is not None:
        artifact_ids.append(request_artifact_id("study.take-back", request.idempotency_key))
    else:
        artifact_ids.append("study:take-back")
    if touched_relation_files:
        artifact_ids.append(RELATION_ARTIFACT)
    payload: dict[str, object] = {
        "ok": True,
        "run_id": run_id,
        "action": action,
        "changed_ids": sorted(set(changed)),
        "stays": stay_list,
        "notes": note_results,
        "private_only": bool(private_changes) and not writes,
    }
    # The private half is written atomically in one journaled batch.
    private_applied = False
    if private_changes and not checking and request is not None:
        store = StudyStore(root)
        try:
            _updated, was_replayed = store.set_exercises_status_batch(
                private_changes,
                op_id=request.idempotency_key,
                intent_sha256=request.intent_sha256,
                response_payload=payload,
            )
        except StudyConflictError as exc:
            raise TransactionIdempotencyConflict(str(exc)) from exc
        except StudyUncertainError as exc:
            raise _refusal(
                f"the private study update outcome is uncertain: {exc}",
                "study.take-back.private-uncertain",
            ) from exc
        except (StudyStoreError, OSError) as exc:
            raise _refusal(
                f"the private study folder could not be written: {exc}",
                "study.take-back.private-refused",
            ) from exc
        if was_replayed:
            payload["replayed"] = True
        private_applied = True
    if checking or writes or request is None or not private_applied:
        return Result(
            payload,
            proposal=TransactionProposal(
                capability="study.take-back",
                writes=writes,
                artifact_ids=artifact_ids,
                expected_revisions=expected_revisions,
                metadata=metadata,
            ),
            private_writes=bool(private_applied),
        )
    return Result(payload, private_writes=True)


_KEPT_PARAGRAPH = (
    "Taking back a run withdraws everything the run added, in all its saves. Nothing is deleted; "
    "every ID still opens. What Aram kept, solved, changed or removed stays exactly as he left it. "
    "A note does not hold its record: the record goes, the note stays and says so. The mark "
    "\"understood\" belongs to the idea and stays. What other runs and curating did stays. What Aram "
    "removed may not be filed again by an agent; what was taken back may. A connection whose two "
    "ends open the same idea after a merge is hidden, not changed. Taking back is a save of its own "
    "and can itself be taken back."
)


def _private_kept_label(repo: Repo, record: Mapping[str, object]) -> dict[str, object]:
    about = str(record.get("about") or "")
    return {
        "id": str(record.get("id")),
        "type": "exercise",
        "title": exercise_title(record.get("number"), str(record.get("task") or "")),
        "topic": names(repo.concepts[about])[0] if about in repo.concepts else about,
        "private": True,
        "status": str(record.get("status") or "active"),
    }


def kept_label(repo: Repo, item_id: str) -> dict[str, object]:
    if item_id.startswith("exercise-"):
        try:
            record = StudyStore(repo.root).exercise(item_id)
        except StudyStoreError:
            record = None
        if record is not None:
            return _private_kept_label(repo, record)
    if item_id.startswith("note-"):
        note = repo.notes.get(item_id)
        if note is not None:
            kind = "exercise" if note.meta.get("role") == "exercise-bank" else "explanation"
            topic = ""
            binding = note.meta.get("material_analysis")
            if isinstance(binding, dict):
                anchors = binding.get("anchors")
                if isinstance(anchors, list) and anchors and isinstance(anchors[0], dict):
                    topic = str(anchors[0].get("topic") or "")
            if not topic and isinstance(note.meta.get("concepts"), list) and note.meta["concepts"]:
                topic = str(note.meta["concepts"][0])
            topic_label = names(repo.concepts[topic])[0] if topic in repo.concepts else topic
            return {
                "id": item_id, "type": kind, "title": str(note.meta.get("title") or item_id),
                "topic": topic_label,
            }
        return {"id": item_id, "type": "explanation", "title": item_id, "topic": ""}
    strengthened = connection_of_evidence_item(item_id)
    parts = (strengthened or item_id).split(".")
    if len(parts) == 3:
        from_id, kind, to_id = parts
        from_label = names(repo.concepts[from_id])[0] if from_id in repo.concepts else from_id
        to_label = names(repo.concepts[to_id])[0] if to_id in repo.concepts else to_id
        phrase = {"requires": "needs", "builds-on": "builds on", "derives": "gives",
                  "generalizes": "general case of", "applies-in": "used in",
                  "motivates": "leads to", "contrasts-with": "not the same as"}.get(kind, kind)
        return {
            "id": item_id, "type": "connection",
            "title": f"{from_label} {phrase} {to_label}" + (
                f", one more page: pdf p. {item_id.rpartition('-p')[2]}" if strengthened else ""
            ),
            "topic": "",
        }
    return {"id": item_id, "type": "connection", "title": item_id, "topic": ""}


def study_kept_runs(root: Path, repo: Repo, *, before: str | None = None) -> dict[str, object]:
    """Every run that kept something: from the receipts, and the private exercises.

    A private exercise never enters a receipt, so its own record names its run.
    Without it an agent could not find, and he could not undo, what stands only there.
    """
    receipts = receipt_documents(root)
    folded = fold_contribution_states(receipts)
    grouped: dict[str, dict[str, object]] = {}

    def _public_sort_key(receipt: Mapping[str, object]) -> tuple[str, int, float]:
        moment_raw = str(receipt.get("committed_at") or "")
        try:
            parsed = _dt.datetime.fromisoformat(moment_raw)
        except ValueError:
            return (moment_raw[:10], 0, 0.0)
        day = parsed.astimezone().date().isoformat()
        epoch = parsed.timestamp()
        tx_id = str(receipt.get("id") or "")
        if tx_id:
            try:
                st = (root / "operations" / "transactions" / f"{tx_id}.yaml").stat()
                if abs(st.st_mtime - epoch) < 2.0:
                    epoch = float(st.st_mtime)
            except OSError:
                pass
        return (day, 0, epoch)

    for receipt in receipts:
        if receipt.get("capability") != "study.save":
            continue
        run = receipt_run(receipt)
        if not run or not isinstance(run.get("id"), str):
            continue
        run_id = str(run["id"])
        sort_key = _public_sort_key(receipt)
        grouped_entry = grouped.setdefault(run_id, {
            "run_id": run_id,
            "committed_at": str(receipt.get("committed_at") or ""),
            "sort_key": sort_key,
            "entries": [],
        })
        if sort_key > cast(tuple[str, int, float], grouped_entry["sort_key"]):
            grouped_entry["sort_key"] = sort_key
        run_entries = cast(list[object], grouped_entry["entries"])
        for item in _receipt_run_items(receipt):
            run_entries.append((item, receipt))
    private_by_run: dict[str, list[dict[str, object]]] = {}
    private_unreadable = False
    store = StudyStore(root)
    try:
        private_records = store.exercises(include_inactive=True)
    except StudyStoreError:
        private_records, private_unreadable = [], True
    for record in private_records:
        run_id = str(record["run"])
        kept_on = str(record["kept_on"])
        private_by_run.setdefault(run_id, []).append(_private_kept_label(repo, record))
        saved_at = cast(int, record["kept_at_ns"]) / 1_000_000_000
        if _dt.date.fromtimestamp(saved_at).isoformat() == kept_on:
            private_sort: tuple[str, int, float] = (kept_on, 0, saved_at)
        else:
            # Only the day is known: such a run leads its day instead of hiding below it.
            private_sort = (kept_on, 1, 0.0)
        entry = grouped.setdefault(run_id, {
            "run_id": run_id,
            "committed_at": kept_on,
            "sort_key": private_sort,
            "entries": [],
        })
        if not entry["entries"] and private_sort > cast(tuple[str, int, float], entry["sort_key"]):
            entry["sort_key"] = private_sort

    def newest_first(row: Mapping[str, object]) -> tuple[str, int, float, str]:
        day, fallback, ts = cast(tuple[str, int, float], row["sort_key"])
        return (day, fallback, ts, str(row["run_id"]))

    ordered = sorted(grouped.values(), key=newest_first, reverse=True)
    if before is not None:
        ids = [str(row["run_id"]) for row in ordered]
        if before not in ids:
            raise _refusal(f'no kept run has the ID "{before}".', "study.kept.unknown-before")
        ordered = ordered[ids.index(before) + 1:]
    total = len(ordered)
    shown = ordered[:10]
    relation_registries: dict[Path, RelationRegistry] | None = None
    runs_out: list[dict[str, object]] = []
    for row in shown:
        entries = cast(list[tuple[dict[str, object], dict[str, object]]], row["entries"])
        item_rows: list[dict[str, object]] = []
        stays: list[dict[str, object]] = []
        taken_dates: list[str] = []
        for item, source_receipt in entries:
            item_id = str(item.get("id"))
            label = kept_label(repo, item_id)
            item_rows.append(label)
            contribution = folded.get(item_id)
            if contribution is not None and contribution.get("latest_action") == "take-back":
                withdrawn_on = contribution.get("take_back_on")
                if isinstance(withdrawn_on, str) and withdrawn_on:
                    taken_dates.append(withdrawn_on)
            if relation_registries is None and not item_id.startswith("note-"):
                relation_registries = _relation_registries(root)
            descriptor, stay = _item_state_for_save(
                root, repo, receipts, source_receipt, item_id, item.get("sha256"),
                relation_registries=relation_registries,
            )
            if stay is not None:
                stay_descriptor = {
                    **stay,
                    **({"title": label.get("title")} if stay.get("reason") == "changed" and label.get("type") == "note" else {}),
                }
                if stay.get("reason") == "changed" and stay_descriptor.get("title"):
                    stay_descriptor["text"] = f"{stay_descriptor['title']}, changed by you on {_day(str(stay.get('date')))}"
                elif stay.get("reason") == "solved":
                    stay_descriptor["text"] = f"{label.get('title') or item_id}, a task is recorded as solved or verified"
                elif stay.get("reason") == "unknown":
                    stay_descriptor["text"] = f"{label.get('title') or item_id}, history unavailable (kept)"
                else:
                    stay_descriptor["text"] = str(item_id)
                stays.append(stay_descriptor)
        item_rows.extend(private_by_run.get(str(row["run_id"]), []))
        taken_back_on = max(taken_dates) if taken_dates else None
        result_entry: dict[str, object] = {
            "run_id": row["run_id"],
            "committed_at": row["committed_at"],
            "items": item_rows,
            "stays": stays,
            "taken_back_on": taken_back_on,
        }
        runs_out.append(result_entry)
    return {
        "schema_version": 1,
        "runs": runs_out,
        "total_runs": total,
        "older_count": max(0, total - len(shown)),
        "older_before": str(shown[-1]["run_id"]) if shown else None,
        "private_unreadable": private_unreadable,
        "paragraph": _KEPT_PARAGRAPH,
        "next": 'study.take-back in "proposal", with a run or with single IDs',
    }


def _study_kept_lines(payload: Mapping[str, object]) -> list[str]:
    runs = payload.get("runs")
    rows = [row for row in runs if isinstance(row, dict)] if isinstance(runs, list) else []
    raw_total = payload.get("total_runs")
    total = raw_total if isinstance(raw_total, int) else len(rows)
    lines = [f"Kept by agents, newest first: {total} runs." if total else "Kept by agents, newest first: none yet."]
    for row in rows:
        day, time_text = _local_day_time(str(row.get("committed_at") or ""))
        extra = ""
        taken = row.get("taken_back_on")
        if isinstance(taken, str) and taken:
            tday, _ttime = _local_day_time(taken)
            extra = f" · taken back on {tday}"
        if time_text:
            lines.append(f"{row.get('run_id')} · {day}, {time_text}{extra}")
        else:
            lines.append(f"{row.get('run_id')} · {day}{extra}")
        for item in cast(list[dict[str, object]], row.get("items") or []):
            kind = str(item.get("type") or "explanation")
            topic = str(item.get("topic") or "")
            id_ = str(item.get("id") or "")
            if kind == "connection":
                lines.append(f"  {item.get('title')} · connection")
            elif item.get("private"):
                gone = {"withdrawn": " · taken back", "rejected": " · thrown out"}.get(
                    str(item.get("status")), "",
                )
                lines.append(f"  {item.get('title')} · {kind} · {topic} · {id_} · private{gone}")
            else:
                lines.append(f"  {item.get('title')} · {kind} · {topic} · {id_}")
        stays = cast(list[dict[str, object]], row.get("stays") or [])
        if stays:
            texts = ", ".join(str(stay.get("text")) for stay in stays)
            lines.append(f"  Stays if taken back: {texts}.")
    raw_older = payload.get("older_count")
    older = raw_older if isinstance(raw_older, int) else 0
    if older:
        lines.append(f"+{older} older: study-kept --before {payload.get('older_before')}")
    if payload.get("private_unreadable"):
        lines.append("The private exercises on this Mac could not be read, so they are missing here.")
    if rows:
        lines.append(str(payload.get("paragraph") or _KEPT_PARAGRAPH))
        lines.append(f"Next: `{payload.get('next')}`")
    return lines


@register("study.kept", kind="porcelain", text=lambda view: "\n".join(
    cast(Sequence[str], view["lines"])
), effects=OperationEffects.READ)
def study_kept(ctx: OpContext, req: dict[str, object]) -> Result:
    """List what agents kept, computed from the receipts (REPLIES 10)."""
    root = ctx.root
    snapshot = ctx.snapshot_id()
    repo = ctx.repo()
    before = req.get("before")
    payload = study_kept_runs(root, repo, before=before if isinstance(before, str) else None)
    payload["snapshot_id"] = snapshot
    if req.get("reply") and not req.get("json"):
        lines = _study_kept_lines(payload)
        return Result(
            {"schema_version": 1, "snapshot_id": snapshot},
            text_view={"snapshot_id": snapshot, "lines": lines},
        )
    return Result(payload)


# ----------------------------------------------------------- understood marks


def study_marks(root: Path) -> dict[str, dict[str, object]]:
    """All private marks by target; an absent or unreadable store reads as none."""
    try:
        return StudyStore(root).marks()
    except StudyStoreError:
        return {}


def lecture_points_shown(repo: Repo, concept_id: str) -> list[str]:
    """Lecture-point IDs that teach ``concept_id`` today, in unit/node order."""
    out: list[str] = []
    for uid in sorted(repo.units):
        data = repo.units[uid].data
        kmap = data.get("knowledge_map") if isinstance(data, dict) else None
        nodes = kmap.get("nodes") if isinstance(kmap, dict) else None
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, dict):
                continue
            concepts = node.get("concept_ids")
            if isinstance(concepts, list) and concept_id in concepts:
                node_id = node.get("id")
                if isinstance(node_id, str) and node_id and node_id not in out:
                    out.append(node_id)
    return out


def point_lookup(repo: Repo, point_id: str) -> tuple[str, dict[str, object]] | None:
    """Resolve a lecture-point ID to ``(unit_id, node)`` across the repository."""
    for uid in sorted(repo.units):
        data = repo.units[uid].data
        kmap = data.get("knowledge_map") if isinstance(data, dict) else None
        nodes = kmap.get("nodes") if isinstance(kmap, dict) else None
        for node in nodes if isinstance(nodes, list) else []:
            if isinstance(node, dict) and node.get("id") == point_id:
                return uid, node
    return None


def point_mark_date(
    repo: Repo, marks: Mapping[str, Mapping[str, object]], point_id: str,
) -> str | None:
    """The day a lecture point reads as understood: its own mark or a topic mark that showed it."""
    direct = marks.get(point_id)
    dates: list[str] = []
    if isinstance(direct, Mapping) and isinstance(direct.get("understood_on"), str):
        dates.append(str(direct["understood_on"]))
    for target, mark in marks.items():
        if target not in repo.concepts:
            continue
        points = mark.get("points_shown")
        if isinstance(points, list) and point_id in points:
            understood_on = mark.get("understood_on")
            if isinstance(understood_on, str):
                dates.append(understood_on)
    return max(dates) if dates else None


@register("understood.set", kind="command", lock="shared",
          effects=OperationEffects.PRIVATE_MEMORY_WRITE)
def understood_set(ctx: OpContext, req: dict[str, object]) -> Result:
    """Set or remove one private mark; only the app's own UI ingress may call it."""
    request = current_gateway_request()
    if request is None or request.ingress != INGRESS_UI:
        raise WriteRefused(
            "Only your click in the LearningOS app can mark a topic or lecture point as understood.",
            site="understood.set.wrong-entrance",
            exit_code=2,
        )
    target = req.get("target")
    understood = req.get("understood")
    if not isinstance(target, str) or not target.strip():
        raise WriteRefused(
            "understood.set needs a topic or lecture-point target.",
            site="understood.set.bad-target", exit_code=2,
        )
    if not isinstance(understood, bool):
        raise WriteRefused(
            "understood.set needs understood true or false.",
            site="understood.set.bad-target", exit_code=2,
        )
    target = target.strip()
    repo = ctx.repo()
    today = observations.today().isoformat()
    store = StudyStore(ctx.root)
    try:
        if target in repo.concepts:
            points_shown = lecture_points_shown(repo, target)
        elif point_lookup(repo, target) is not None:
            points_shown = [target]
        else:
            raise WriteRefused(
                f'No topic or lecture point has the ID "{target}".',
                site="understood.set.unknown-target", exit_code=2,
            )
        if understood:
            mark = store.set_mark(target, today, points_shown=points_shown)
            return Result({
                "ok": True,
                "target": target,
                "understood": True,
                "understood_on": mark["understood_on"],
                "points_shown": list(cast(Sequence[str], mark["points_shown"])),
            })
        removed = store.clear_mark(target)
        return Result({
            "ok": True,
            "target": target,
            "understood": False,
            "understood_on": None,
            "points_shown": [],
            "removed": removed,
        })
    except StudyStoreError as exc:
        raise WriteRefused(
            f"The private study folder could not be written: {exc}",
            site="understood.set.store-refused", exit_code=2,
        ) from exc

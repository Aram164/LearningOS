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
from learning_os.derive.validation import validate
from learning_os.domain import note_form
from learning_os.domain.failures import WriteRefused
from learning_os.domain.practice import exercise_label, exercise_title
from learning_os.domain.relations import quote_on_page
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.topic_names import (
    TopicNameIndex,
    build_topic_index,
    find,
    fold,
    named_lecture,
    names,
    nearest,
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
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.materials.pdf_text import PDFTextError, pdf_page_text, pdf_reader
from learning_os.store.materials.resolution import parse_material_uri, resolve_material_target
from learning_os.store.materials.search_index import (
    GenerationError,
    material_source_index,
    open_index,
    resolve_doc_prefix,
)
from learning_os.store.practice import verified_binding, verified_page
from learning_os.store.study_store import (
    StudyStore,
    StudyStoreError,
    exercise_content_sha256,
)
from learning_os.store.transactions import parse_expected_revisions

STUDY_DELEGATION = "system/contracts/delegations/study-agent.yaml"
STUDY_CAPABILITIES = frozenset({"study.save", "study.take-back"})
RELATION_ARTIFACT = "registry-concept-relations"
NOTES_PREFIX = Path("knowledge/notes")

_STUDY_DELEGATION_KEYS = frozenset({
    "schema_version", "delegate", "granted_by", "granted", "expires",
    "status", "capability", "channel", "max_operations",
})

EXPLANATION_KINDS = frozenset({
    "derivation", "implementation", "intuition", "course-aligned",
    "orientation", "advanced-reference",
})
LOOSE_RELATION_KINDS = frozenset({
    "generalizes", "derives", "contrasts-with", "motivates",
    "applies-in", "builds-on",
})
EXERCISE_ORIGINS = frozenset({"aram", "agent", "official", "other"})
WRONG_ENTRANCE = (
    "study.save is only open to the study chat. In a work session use "
    "note.create or concept.relations.change."
)
PROGRAM_WRITTEN_FIELDS = frozenset({
    "id", "created", "reviewed", "role", "state", "authorship",
    "transcription", "semantic_review", "concepts", "sources", "attachments",
    "contexts", "evidence", "supersedes", "atlas_question",
    "material_analysis", "claims", "claim_refs", "path", "file", "file_name",
    "links", "headings", "made_by", "sources_section", "source",
    "file_sha256", "recorded_source_digest", "inspected_range",
    "frozen_input_sha256", "frozen_input_bytes", "anchors", "run",
})
_LIMITS = {
    "title": 60,
    "shows": 200,
    "needs": 120,
    "leaves_out": 160,
    "text": 1500,
    "reason": 120,
}
_HANDLE_RE = re.compile(r"^([0-9a-f]{12}):([1-9][0-9]*)(?:-([1-9][0-9]*))?$")
_RUN_RE = re.compile(r"^run-[0-9]{8}-[0-9a-f]{8}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_EXERCISE_MARKER_RE = re.compile(r"<!-- learningos-exercise: (\{.*?\}) -->")
_REJECTED_REASON = "rejected by Aram"
_NOTE_ID_RE = re.compile(r"^note-[a-z0-9]+(?:-[a-z0-9]+)*$")

_ITEM_FIELDS: dict[str, frozenset[str]] = {
    "explanation": frozenset({
        "type", "about", "also", "kind", "title", "shows", "needs",
        "leaves_out", "text", "pages", "also_used",
    }),
    "connection": frozenset({
        "type", "from", "kind", "to", "reason", "page", "quote",
    }),
    "guess": frozenset({"type", "from", "kind", "to", "reason"}),
    "exercise": frozenset({
        "type", "about", "task", "solution", "solution_by", "origin",
        "place", "number",
    }),
}

Item = TypedDict("Item", {
    "type": str, "about": str, "also": list[str], "kind": str,
    "title": str, "shows": str, "needs": str, "leaves_out": str,
    "text": str, "pages": list[str], "also_used": list[str],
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
    out: dict[str, object] = {"state": "missing", "expires": None, "today": observations.today().isoformat()}
    if path.is_symlink() or not path.is_file():
        return out
    try:
        raw = path.read_bytes()
        data = yaml.load(raw.decode("utf-8"), Loader=UniqueKeySafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        out["state"] = "malformed"
        return out
    if not isinstance(data, dict) or set(data) != _STUDY_DELEGATION_KEYS:
        out["state"] = "malformed"
        return out
    expires = data.get("expires")
    if isinstance(expires, _dt.date) and not isinstance(expires, _dt.datetime):
        out["expires"] = expires.isoformat()
    if data.get("status") != "active":
        out["state"] = "suspended"
        return out
    granted = data.get("granted")
    today = observations.today()
    if type(granted) is not _dt.date or type(expires) is not _dt.date:
        out["state"] = "malformed"
        return out
    if today < granted:
        out["state"] = "not-yet"
    elif today > expires:
        out["state"] = "expired"
    else:
        out["state"] = "active"
    return out


def study_delegation(root: Path) -> tuple[dict[str, object], str]:
    """The active study-agent permission and SHA-256 of its exact bytes."""
    path = root / STUDY_DELEGATION

    def refuse(why: str) -> WriteRefused:
        return _item_refusal(
            f"the study-agent permission is not active: {why}",
            None, 1, "study.save.delegation",
        )

    if path.is_symlink() or not path.is_file():
        raise refuse(f"{STUDY_DELEGATION} is missing")
    raw = path.read_bytes()
    try:
        data = yaml.load(raw.decode("utf-8"), Loader=UniqueKeySafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise refuse(f"{STUDY_DELEGATION} is unreadable ({exc})") from exc
    if (
        not isinstance(data, dict)
        or set(data) != _STUDY_DELEGATION_KEYS
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or data["delegate"] != "study-agent"
        or data["granted_by"] != "aram"
        or data["capability"] != "study.save"
        or data["channel"] != "codex"
        or type(data["max_operations"]) is not int
        or not 1 <= data["max_operations"] <= 50
        or type(data["expires"]) is not _dt.date
        or type(data["granted"]) is not _dt.date
    ):
        raise refuse(f"{STUDY_DELEGATION} does not have the declared shape")
    if data["status"] != "active":
        raise refuse(f"its status is {data['status']}")
    today = observations.now().date()
    if not data["granted"] <= today <= data["expires"]:
        raise refuse(f"it covers {data['granted']} to {data['expires']}, not {today}")
    return data, "sha256:" + hashlib.sha256(raw).hexdigest()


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
        for field in ("about", "kind", "title", "shows", "needs", "leaves_out", "text"):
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
            if not 3 <= len(words) <= 12:
                raise _item_refusal(
                    f"a quote has {len(words)} words; use 3 to 12 words from the page.",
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
    near_ids = nearest(word, repo.concepts, index=index)
    labels = [names(repo.concepts[cid])[0] for cid in near_ids[:3]]
    nearby = ", ".join(f'"{label}"' for label in labels) if labels else "none"
    return f'no topic, lecture point or lecture is called "{word}". Nearest: {nearby}.'


def _material_file_info(
    root: Path,
    repo: Repo,
    prefix: str,
    page: int,
    end: int | None,
    index: int,
    total: int,
) -> PageInfo:
    found = resolve_doc_prefix(root, prefix)
    if found is None:
        found = _manifest_doc_prefix(root, prefix)
    if found is None:
        raise _item_refusal(
            f"No file begins with {prefix}. The handles stand in the replies of material-search and inspect.",
            index, total, "study.save.unknown-file",
        )
    sha, material_path, pages_total = found
    bad = None
    if page > pages_total:
        bad = page
    elif end is not None and end > pages_total:
        bad = end
    if bad is not None:
        raise _item_refusal(
            f"{Path(material_path).name} has {pages_total} pages, not {bad}.",
            index, total, "study.save.page-missing",
        )
    live_path = _materials_file(repo, material_path)
    try:
        content = live_path.read_bytes()
    except OSError as exc:
        raise _item_refusal(
            f"the file for {prefix} cannot be read: {exc}", index, total,
            "study.save.page-missing",
        ) from exc
    live_sha = hashlib.sha256(content).hexdigest()
    if live_sha != sha:
        raise _item_refusal(
            f"the file for {prefix} changed since it was indexed; open it again.",
            index, total, "study.save.stale-file",
        )
    owner = _owner_source(repo, material_path)
    relpath = _material_relpath(repo, material_path, owner)
    try:
        reader = pdf_reader(content)
        page_count = len(reader.pages)
    except PDFTextError as exc:
        raise _item_refusal(
            f"the file for {prefix} cannot be read as a PDF: {exc}",
            index, total, "study.save.page-missing",
        ) from exc
    if page > page_count or (end is not None and end > page_count):
        raise _item_refusal(
            f"{Path(material_path).name} has {page_count} pages, not {page if page > page_count else end}.",
            index, total, "study.save.page-missing",
        )
    return {
        "sha": sha,
        "material_path": material_path,
        "material_relpath": relpath,
        "pages_total": pages_total,
        "content": content,
        "owner": owner,
        "live_path": live_path,
    }


def _manifest_doc_prefix(root: Path, prefix: str) -> tuple[str, str, int] | None:
    manifest_path = root / "records" / "materials-manifest.yaml"
    if not manifest_path.is_file():
        return None
    try:
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict):
        return None
    matches = sorted(
        (str(row.get("sha256")), rel)
        for rel, row in files.items()
        if isinstance(row, dict) and str(row.get("sha256", "")).startswith(prefix)
    )
    if not matches or len({sha for sha, _ in matches}) != 1:
        return None
    sha, rel = matches[0]
    try:
        content = (root.parent / "materials" / rel).read_bytes()
        reader = pdf_reader(content)
        pages_total = len(reader.pages)
    except (OSError, PDFTextError):
        return None
    return sha, rel, pages_total


def _materials_file(repo: Repo, relative: str) -> Path:
    box = repo.learningos_root / "materials"
    target = (box / relative).resolve()
    try:
        target.relative_to(box.resolve())
    except ValueError:
        raise WriteRefused(
            "material path escapes materials/",
            site="study.save.material-boundary",
            exit_code=2,
        ) from None
    return target


def _owner_source(repo: Repo, material_path: str) -> str | None:
    owners = material_source_index(repo).get(material_path) or []
    if len(owners) == 1:
        return owners[0]
    return owners[0] if owners else None


def _material_relpath(repo: Repo, material_path: str, owner: str | None) -> str:
    if owner is None or owner not in repo.sources:
        return material_path
    uri = repo.sources[owner].get("material")
    parsed = parse_material_uri(uri)
    if parsed is None:
        return material_path
    if parsed.path.lower().endswith(".pdf"):
        return parsed.path
    try:
        folder = resolve_material_target(
            str(uri), resolution_root=repo.materials_root,
            boundary_root=repo.learningos_root / "materials",
        ).resolve()
        box = repo.learningos_root / "materials"
        rel = (box / material_path).resolve().relative_to(folder).as_posix()
    except (OSError, ValueError, RuntimeError):
        return parsed.path
    return f"{parsed.path.rstrip('/')}/{rel}"


def _source_label(repo: Repo, owner: str | None, material_path: str) -> str:
    if owner and owner in repo.sources:
        title = str(repo.sources[owner].get("title") or "").strip()
        if title:
            return title.split("—")[0].strip() or title
    return Path(material_path).name


def _readable(page_text: str) -> bool:
    return len(re.sub(r"\W", "", page_text)) >= 40


def _text_cache_dir(root: Path, sha: str) -> Path:
    return root / "generated" / ".text-cache" / sha


def _page_text(root: Path, sha: str, content: bytes, page: int) -> str:
    cached = _text_cache_dir(root, sha) / f"pp-{page:04d}.txt"
    if cached.is_file():
        try:
            return cached.read_text(encoding="utf-8")
        except OSError:
            pass
    try:
        reader = open_index(root)
        try:
            rows = reader.connect().execute(
                "select body from material_fts where sha256 = ? and page_no = ?",
                (sha, page),
            ).fetchall()
        finally:
            reader.close()
        if rows:
            return str(rows[0][0] or "")
    except (GenerationError, Exception):
        pass
    try:
        pdf = pdf_reader(content)
        return pdf_page_text(pdf, page)
    except PDFTextError:
        return ""


def _all_page_texts(root: Path, sha: str, content: bytes) -> dict[int, str]:
    cache_dir = _text_cache_dir(root, sha)
    if cache_dir.is_dir():
        files = sorted(cache_dir.glob("pp-*.txt"))
        if files:
            texts: dict[int, str] = {}
            for path in files:
                match = re.fullmatch(r"pp-(\d+)\.txt", path.name)
                if match:
                    try:
                        texts[int(match.group(1))] = path.read_text(encoding="utf-8")
                    except OSError:
                        pass
            if texts:
                return texts
    try:
        reader = open_index(root)
        try:
            rows = reader.connect().execute(
                "select page_no, body from material_fts where sha256 = ?",
                (sha,),
            ).fetchall()
        finally:
            reader.close()
        if rows:
            return {int(page): str(body or "") for page, body in rows}
    except (GenerationError, Exception):
        pass
    try:
        pdf = pdf_reader(content)
        return {
            number: pdf_page_text(pdf, number)
            for number in range(1, len(pdf.pages) + 1)
        }
    except PDFTextError:
        return {}


def _span_label(first: int, last: int) -> str:
    return f"pdf p. {first}" if first == last else f"pdf pp. {first}\u2013{last}"


def _locator(first: int, last: int) -> str:
    return f"pdf p. {first}" if first == last else f"pdf pp. {first}\u2013{last}"


# ------------------------------------------------------ rejection and duplicates


def _receipt_day_for(root: Path, identifiers: Sequence[str]) -> str:
    wanted = set(identifiers)
    latest: str | None = None
    receipts = root / "operations" / "transactions"
    if receipts.is_dir():
        for path in sorted(receipts.glob("transaction-*.yaml")):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(data, dict):
                continue
            metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            touched: set[str] = set()
            for key in ("created_ids", "updated_ids"):
                value = metadata.get(key) if isinstance(metadata, dict) else None
                if isinstance(value, list):
                    touched.update(str(item) for item in value)
            if wanted & touched:
                committed = data.get("committed_at")
                if isinstance(committed, str):
                    day = committed[:10]
                    if latest is None or day > latest:
                        latest = day
    return latest or observations.today().isoformat()


def _exercise_meta_from_note(note: Note) -> dict[str, object] | None:
    body = note.body or ""
    match = _EXERCISE_MARKER_RE.search(body)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _rejected_explanation(repo: Repo, about_id: str, digest: str, start: int, end: int) -> Note | None:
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
        if topic != about_id:
            continue
        if str(binding.get("recorded_source_digest", "")) != digest:
            continue
        raw_inspected = binding.get("inspected_range")
        inspected: dict[str, object] = cast(dict[str, object], raw_inspected) if isinstance(raw_inspected, dict) else {}
        raw_start, raw_end = inspected.get("start"), inspected.get("end")
        if not isinstance(raw_start, int) or not isinstance(raw_end, int):
            continue
        old_start = raw_start
        old_end = raw_end
        if start <= old_end and old_start <= end:
            return note
    return None


def _private_exercise_records(root: Path) -> list[dict[str, object]]:
    try:
        return StudyStore(root).exercises(include_inactive=True)
    except StudyStoreError as exc:
        raise StudyStoreError(str(exc)) from exc


def _is_private_exercise(item: Mapping[str, object]) -> bool:
    return item.get("type") == "exercise" and item.get("origin") in ("official", "other")


def _check_rejected(
    root: Path, repo: Repo, item: Item, resolved: Resolved,
    index: int, total: int,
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
        bad = _rejected_explanation(
            repo, resolved["about_id"], page["sha"], resolved["start"], resolved["end"],
        )
        if bad is not None:
            day = _receipt_day_for(root, [bad.id])
            raise _item_refusal(
                f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                index, total, "study.save.rejected",
            )
    else:  # exercise
        task = " ".join(str(item["task"]).split())
        place = item.get("place")
        number = item.get("number")
        for note in repo.notes.values():
            meta = note.meta
            if meta.get("role") != "exercise-bank":
                continue
            if meta.get("state") != "deprecated" or meta.get("semantic_review") != "user-reviewed":
                continue
            stored = _exercise_meta_from_note(note)
            if stored is None:
                continue
            if stored.get("place") == place and stored.get("number") == number and place is not None and number is not None:
                day = _receipt_day_for(root, [note.id])
                raise _item_refusal(
                    f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                    index, total, "study.save.rejected",
                )
            if " ".join(str(stored.get("task") or "").split()) == task:
                day = _receipt_day_for(root, [note.id])
                raise _item_refusal(
                    f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                    index, total, "study.save.rejected",
                )
        try:
            private_records = _private_exercise_records(root)
        except StudyStoreError as exc:
            raise _item_refusal(
                f"the private study folder could not be read: {exc}",
                index, total, "study.save.private-unreadable",
            ) from exc
        for record in private_records:
            if record.get("status") != "rejected":
                continue
            same_place = (
                place is not None and number is not None
                and record.get("place") == place
                and str(record.get("number")) == str(number)
            )
            same_text = (
                " ".join(str(record.get("task") or "").split()) == task
            )
            if same_place or same_text:
                day = str(record.get("kept_on") or observations.today().isoformat())
                raise _item_refusal(
                    f"Aram threw this out on {_day(day)}. It comes back only on his word.",
                    index, total, "study.save.rejected",
                )


def _check_exists(
    root: Path, repo: Repo, item: Item, resolved: Resolved,
    index: int, total: int, seen: set[tuple[object, ...]],
) -> None:
    kind = item["type"]
    if kind == "explanation":
        page = resolved["page_info"]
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
            if (
                meta.get("title") == item["title"]
                and anchor.get("topic") == resolved["about_id"]
                and anchor.get("purpose") == item["kind"]
                and str(binding.get("recorded_source_digest", "")) == page["sha"]
                and inspected.get("start") == resolved["start"]
                and inspected.get("end") == resolved["end"]
            ):
                raise _item_refusal(
                    f'"{item["title"]}" exists already as {note.id}.',
                    index, total, "study.save.exists-already",
                )
        identity: tuple[object, ...] = (
            "explanation", resolved["about_id"], page["sha"],
            tuple(resolved["pages"]), item["kind"], item["title"],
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
        task = " ".join(str(item["task"]).split())
        place = item.get("place")
        number = item.get("number")
        for note in repo.notes.values():
            meta = note.meta
            if meta.get("role") != "exercise-bank" or meta.get("state") == "deprecated":
                continue
            stored = _exercise_meta_from_note(note)
            if stored is None:
                continue
            same_place = place is not None and number is not None and stored.get("place") == place and str(stored.get("number")) == str(number)
            same_text = " ".join(str(stored.get("task") or "").split()) == task
            if same_place or same_text:
                raise _item_refusal(
                    f"this exercise exists already as {note.id}.",
                    index, total, "study.save.exists-already",
                )
        private_records = _private_exercise_records(root)
        for record in private_records:
            if record.get("status") != "active":
                continue
            same_place = (
                place is not None and number is not None
                and record.get("place") == place
                and str(record.get("number")) == str(number)
            )
            same_text = (
                " ".join(str(record.get("task") or "").split()) == task
            )
            if same_place or same_text:
                raise _item_refusal(
                    f"this exercise exists already as {record.get('id')}.",
                    index, total, "study.save.exists-already",
                )
        identity = ("exercise", task, place, number)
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


def _format_also(repo: Repo, entry: str, index: int, total: int, root: Path) -> str:
    if _HANDLE_RE.fullmatch(entry):
        match = _HANDLE_RE.fullmatch(entry)
        assert match is not None
        prefix = match.group(1)
        first = int(match.group(2))
        last = int(match.group(3) or match.group(2))
        if last < first:
            raise _item_refusal("a page range must run upward.", index, total, "study.save.bad-pages")
        info = _material_file_info(root, repo, prefix, last, None, index, total)
        label = _source_label(repo, info["owner"], info["material_path"])
        return f"{label}, {_locator(first, last)}"
    return entry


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


def _exercise_body(
    label: str, task: str, solution: object, solution_by: object,
    marker: dict[str, object],
) -> str:
    if isinstance(solution, str) and solution.strip():
        sol = solution.strip()
        if solution_by == "agent" and not sol.startswith("Unchecked, by the agent."):
            sol = "Unchecked, by the agent. " + sol
        sol_lines = sol.splitlines()
    else:
        sol_lines = ["None recorded."]
    quoted = "\n".join("> " + line if line else ">" for line in sol_lines)
    payload = json.dumps(marker, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        f"**{label}.** {task.strip()}\n\n"
        f"> [!success]- Solution\n{quoted}\n\n"
        f"<!-- learningos-exercise: {payload} -->\n"
    )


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
        max_items = 8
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

    # 2. names resolved
    repo = ctx.repo()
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
                info = _material_file_info(root, repo, match.group(1), first, last, i, total)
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
            pages.sort()
            resolved["page_info"] = seen_files
            resolved["pages"] = pages
            resolved["start"] = pages[0]
            resolved["end"] = pages[-1]
            resolved["also_texts"] = [
                _format_also(repo, entry, i, total, root) for entry in item["also_used"]
            ]
        elif kind == "connection":
            match = _HANDLE_RE.fullmatch(item["page"])
            if match is None or match.group(3) is not None:
                raise _item_refusal(
                    f'"{item["page"]}" is not one page handle like 0123456789ab:4.',
                    i, total, "study.save.bad-page-handle",
                )
            page_num = int(match.group(2))
            info = _material_file_info(root, repo, match.group(1), page_num, None, i, total)
            resolved["page_info"] = info
            resolved["page_num"] = page_num

    # 4. quote on the page
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        if item["type"] != "connection":
            continue
        info = resolved["page_info"]
        page_num = resolved["page_num"]
        page_text = _page_text(root, info["sha"], info["content"], page_num)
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
                "Open the page and copy them exactly, at most 12 words.",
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
                "Open the page and copy them exactly, at most 12 words.",
                i, total, "study.save.quote-not-on-page",
            )
        resolved["admission_binding"] = admission_binding

    # 5. thrown out before
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        _check_rejected(root, repo, item, resolved, i, total)

    # 6. exists already
    seen: set[tuple[object, ...]] = set()
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        _check_exists(root, repo, item, resolved, i, total, seen)

    # 7. whole validation: an older error anywhere stops the save before writing.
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
    try:
        private_existing = _private_exercise_records(root)
    except StudyStoreError as exc:
        raise _refusal(
            f"the private study folder could not be read: {exc}",
            "study.save.private-unreadable",
        ) from exc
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
            page_texts = _all_page_texts(root, info["sha"], info["content"])
            words = note_form.page_words(page_texts, resolved["start"]) if resolved["start"] in page_texts else ""
            verified_all = bool(info["owner"])
            if verified_all:
                for page_number in resolved["pages"]:
                    page_value, page_problem = verified_page(repo, {
                        "source_id": info["owner"],
                        "material_relpath": info["material_relpath"],
                        "file_sha256": info["sha"],
                        "page": page_number,
                    })
                    if page_problem is not None or page_value is None or not _readable(page_value):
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
                first_text = _page_text(root, info["sha"], info["content"], resolved["start"])
                if info["owner"] and not _readable(first_text):
                    footer["checked_text"] = (
                        f"the page exists, its text cannot be read, {note_form.day(today)}, "
                        f"file version {info['sha'][:12]}"
                    )
                else:
                    footer["checked_text"] = "not checked by the program"
            body_text = note_form.render(
                {
                    "title": item["title"],
                    "shows": item["shows"],
                    "needs": item["needs"],
                    "leaves_out": item["leaves_out"],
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
            folder = _domain_folder(repo, about_id, resolved["concept_id"])
            path = root / NOTES_PREFIX / folder / f"{note_id}.md"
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
                row = {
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
                note_results.append(row)
                private_results.append(row)
                planned_private.append((record, row, is_new))
                continue
            about_label = names(repo.concepts[resolved["concept_id"]])[0] if resolved["concept_id"] else about_id
            prefix = f"note-exercise-{_slug(about_id.removeprefix('concept-'))}-{_slug(label)}"
            note_id, _ = _note_id(prefix[:60], repo, taken_notes)
            taken_notes.add(note_id)
            title = f"Exercise {label}: {about_label}"
            if len(title) > 60:
                title = title[:59].rstrip() + "…"
            marker: dict[str, object] = {
                "about": about_id,
                "place": item.get("place"),
                "number": item.get("number"),
                "task": item["task"],
            }
            body_text = _exercise_body(label, item["task"], item.get("solution"), item.get("solution_by"), marker)
            body_bytes = body_text.encode("utf-8")
            meta = {
                "id": note_id,
                "type": "note",
                "title": title,
                "created": today,
                "role": "exercise-bank",
                "state": "rough",
                "authorship": "operator-drafted",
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
                evidence_binding = {
                    "source_id": info["owner"],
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
                        "Open the page and copy them exactly, at most 12 words.",
                        None, 1, "study.save.quote-not-on-page",
                    )
                row: dict[str, object] = {
                    "from": from_id,
                    "type": item["kind"],
                    "to": to_id,
                    "context": item["reason"],
                    "source": info["owner"],
                    "origin": "pilot",
                    "evidence": [evidence_binding],
                }
            else:
                row = {
                    "from": from_id,
                    "type": item["kind"],
                    "to": to_id,
                    "context": "Guess: " + item["reason"],
                    "origin": "aram",
                }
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
            if target_path is not None and target_index is not None:
                old = relations[target_path]["relations"][target_index]
                if old.get("status", "active") == "retracted":
                    relations[target_path]["relations"][target_index] = row
                    touched_relation_files.add(target_path)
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
            fingerprint = hashlib.sha256(
                json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            run_items.append({"id": name, "sha256": fingerprint})
            connection_results.append({
                "id": name,
                "from": from_id,
                "type": item["kind"],
                "to": to_id,
                "origin": row.get("origin"),
            })
            if name not in created:
                created.append(name)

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

    checking = ctx.invocation == "check"
    private_applied = False
    if planned_private and not checking and request is not None:
        store = StudyStore(root)
        for record, row, is_new in planned_private:
            if not is_new:
                private_applied = True
                continue
            try:
                saved = store.save_exercise(record, create_only=True)
            except StudyStoreError as exc:
                existing = None
                if "already exists" in str(exc):
                    try:
                        existing = store.exercise(str(record["id"]))
                    except StudyStoreError:
                        existing = None
                if existing is not None and existing.get("sha256") == exercise_content_sha256(record):
                    private_applied = True
                    continue
                raise _refusal(
                    f"the private study folder could not be written: {exc}",
                    "study.save.private-refused",
                ) from exc
            except OSError as exc:
                raise _refusal(
                    f"the private study folder could not be written: {exc}",
                    "study.save.private-refused",
                ) from exc
            row["id"] = str(saved["id"])
            private_applied = True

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


def _receipt_meta(receipt: Mapping[str, object]) -> dict[str, object]:
    raw = receipt.get("metadata")
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def receipt_run(receipt: Mapping[str, object]) -> dict[str, object] | None:
    raw = _receipt_meta(receipt).get("run")
    return cast(dict[str, object], raw) if isinstance(raw, dict) else None


def _receipt_run_items(receipt: Mapping[str, object]) -> list[dict[str, object]]:
    run = receipt_run(receipt)
    items = run.get("items") if run else None
    if not isinstance(items, list):
        return []
    return [cast(dict[str, object], item) for item in items if isinstance(item, dict)]


def _receipt_ids(receipt: Mapping[str, object]) -> set[str]:
    meta = _receipt_meta(receipt)
    out: set[str] = set()
    for key in ("created_ids", "updated_ids"):
        value = meta.get(key)
        if isinstance(value, list):
            out.update(str(item) for item in value)
    for item in _receipt_run_items(receipt):
        if isinstance(item.get("id"), str):
            out.add(str(item["id"]))
    return out


def _connection_fingerprint(row: Mapping[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(dict(row), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _find_connection(
    root: Path, name: str,
) -> tuple[dict[Path, RelationRegistry], Path, int, dict[str, object]] | None:
    parts = name.split(".")
    if len(parts) != 3:
        return None
    from_id, kind, to_id = parts
    registries = _relation_registries(root)
    for path, data in registries.items():
        for index, row in enumerate(data["relations"]):
            if (
                row.get("from") == from_id
                and row.get("type") == kind
                and row.get("to") == to_id
            ):
                return registries, path, index, row
    return None


def _local_day_time(iso: str) -> tuple[str, str]:
    try:
        moment = _dt.datetime.fromisoformat(iso).astimezone()
    except ValueError:
        return iso[:10], ""
    return note_form.day(moment.date().isoformat()), moment.strftime("%H:%M")


def _note_file_sha(note: Note) -> str | None:
    try:
        return hashlib.sha256(note.path.read_bytes()).hexdigest()
    except OSError:
        return None


def _receipt_writes_path(receipt: Mapping[str, object], relative: str) -> bool:
    writes = receipt.get("writes")
    if not isinstance(writes, list):
        return False
    return any(
        isinstance(row, dict) and row.get("path") == relative for row in writes
    )


def _later_change(
    receipts: Sequence[dict[str, object]], source_receipt: Mapping[str, object],
    item_id: str, note_relative: str | None,
) -> str | None:
    source_id = str(source_receipt.get("id", ""))
    later: str | None = None
    for receipt in receipts:
        if str(receipt.get("id", "")) <= source_id:
            continue
        if item_id in _receipt_ids(receipt) or (
            note_relative is not None and _receipt_writes_path(receipt, note_relative)
        ):
            committed = receipt.get("committed_at")
            if isinstance(committed, str):
                later = committed
    return later


def _exercise_solved(root: Path, repo: Repo, note: Note) -> bool:
    if note.meta.get("role") != "exercise-bank":
        return False
    try:
        from learning_os.domain.practice import extract_items
        from learning_os.store.practice import CHECKED_STATUSES, load_sidecar

        extracted = extract_items(note.id, note.meta.get("role"), note.body or "")
        if not extracted.items:
            return False
        sidecar = load_sidecar(root)
        item_ids = {item.item_id for item in extracted.items}
        return any(
            row.get("item_id") in item_ids and row.get("status") in CHECKED_STATUSES
            for row in sidecar.get("items", [])
        )
    except Exception:
        return False


def _item_state_for_save(
    root: Path, repo: Repo, receipts: Sequence[dict[str, object]],
    source_receipt: Mapping[str, object], item_id: str, fingerprint: object,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return (current descriptor, stay reason) for one saved item."""
    if item_id.startswith("note-"):
        note = repo.notes.get(item_id)
        if note is None:
            return None, {"id": item_id, "reason": "the note is missing"}
        relative = note.path.relative_to(root).as_posix()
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
        later = _later_change(receipts, source_receipt, item_id, relative)
        if later is not None:
            return {"kind": "note", "note": note, "relative": relative}, {
                "id": item_id, "reason": "changed", "date": later[:10],
                "title": str(note.meta.get("title") or item_id),
            }
        if _exercise_solved(root, repo, note):
            return {"kind": "note", "note": note, "relative": relative}, {
                "id": item_id, "reason": "solved", "date": None,
            }
        return {"kind": "note", "note": note, "relative": relative}, None
    found = _find_connection(root, item_id)
    if found is None:
        parts = item_id.split(".")
        if len(parts) == 3:
            from_id, _kind, to_id = parts
            candidates = []
            for candidate_path, data in _relation_registries(root).items():
                for candidate_index, candidate in enumerate(data["relations"]):
                    if candidate.get("from") == from_id and candidate.get("to") == to_id:
                        candidates.append((candidate_path, candidate_index, candidate))
            if len(candidates) == 1:
                candidate_path, candidate_index, candidate = candidates[0]
                later = _later_change(receipts, source_receipt, item_id, None)
                try:
                    changed = _dt.date.fromtimestamp(candidate_path.stat().st_mtime).isoformat()
                except OSError:
                    changed = observations.today().isoformat()
                return None, {
                    "id": item_id, "reason": "changed",
                    "date": later[:10] if later else changed,
                }
        return None, {"id": item_id, "reason": "the connection is missing"}
    _registries, path, _index, row = found
    if row.get("origin") == "aram" and str(row.get("context", "")).startswith("Guess: "):
        return {"kind": "connection", "path": path, "row": row}, {
            "id": item_id, "reason": "guess", "date": None,
        }
    if _connection_fingerprint(row) != fingerprint:
        later = _later_change(receipts, source_receipt, item_id, None)
        try:
            changed = _dt.date.fromtimestamp(path.stat().st_mtime).isoformat()
        except OSError:
            changed = observations.today().isoformat()
        return {"kind": "connection", "path": path, "row": row}, {
            "id": item_id, "reason": "changed", "date": later[:10] if later else changed,
        }
    later = _later_change(receipts, source_receipt, item_id, None)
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
    for raw_id in ids_value:
        item_id = raw_id.strip()
        matches: list[tuple[str, object, Mapping[str, object] | None]] = []
        for receipt in reversed(receipts):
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
    receipts = receipt_documents(root)
    try:
        private_records = {
            str(record["id"]): record
            for record in StudyStore(root).exercises(include_inactive=True)
        }
    except StudyStoreError as exc:
        raise _refusal(
            f"the private study folder could not be read: {exc}",
            "study.take-back.private-unreadable",
        ) from exc
    targets, target_is_takeback = _takeback_targets(root, req, receipts, private_records)
    action = _takeback_action_name(req, target_is_takeback)
    repo = ctx.repo()
    writes: dict[Path, bytes | str] = {}
    changed: list[str] = []
    stay_list: list[dict[str, object]] = []
    private_changes: list[tuple[str, str]] = []
    run_items: list[dict[str, str]] = []
    relation_registries: dict[Path, RelationRegistry] | None = None
    touched_relation_files: set[Path] = set()
    note_results: list[dict[str, object]] = []

    for item_id, fingerprint, source_receipt in targets:
        if item_id in private_records:
            record = private_records[item_id]
            current = str(record.get("status") or "active")
            if action == "restore":
                if current == "active":
                    stay_list.append({"id": item_id, "reason": "not taken back", "date": None})
                    continue
                new_status = "active"
            elif action == "reject":
                if current == "rejected":
                    stay_list.append({"id": item_id, "reason": "rejected", "date": None})
                    continue
                new_status = "rejected"
            else:
                if current == "withdrawn":
                    stay_list.append({"id": item_id, "reason": "not taken back", "date": None})
                    continue
                if current == "rejected":
                    stay_list.append({"id": item_id, "reason": "rejected", "date": None})
                    continue
                new_status = "withdrawn"
            private_changes.append((item_id, new_status))
            changed.append(item_id)
            continue
        if action == "restore":
            takers = [
                receipt for receipt in receipts
                if receipt.get("capability") == "study.take-back"
                and item_id in _receipt_ids(receipt)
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
                found = _find_connection(root, item_id)
                if found is None:
                    stay_list.append({"id": item_id, "reason": "missing", "date": None})
                    continue
                registries, path, index, row = found
                if row.get("origin") == "aram" and str(row.get("context", "")).startswith("Guess: "):
                    stay_list.append({"id": item_id, "reason": "guess", "date": None})
                    continue
                later = _later_change(receipts, taker, item_id, None)
                current_fp = _connection_fingerprint(row)
                if taker_fp is None or current_fp != taker_fp or later is not None:
                    date = later[:10] if later else _dt.date.fromtimestamp(path.stat().st_mtime).isoformat()
                    stay_list.append({"id": item_id, "reason": "changed", "date": date})
                    continue
                restored = {
                    key: value for key, value in row.items()
                    if key not in ("status", "status_reason")
                }
                if relation_registries is None:
                    relation_registries = registries
                registries[path]["relations"][index] = restored
                touched_relation_files.add(path)
                changed.append(item_id)
                run_items.append({"id": item_id, "sha256": _connection_fingerprint(restored)})
            continue

        assert source_receipt is not None
        descriptor, stay = _item_state_for_save(
            root, repo, receipts, source_receipt, item_id, fingerprint,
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
            path = cast(Path, descriptor["path"])
            row = cast(dict[str, object], descriptor["row"])
            if relation_registries is None:
                relation_registries = _relation_registries(root)
            for index, existing in enumerate(relation_registries[path]["relations"]):
                if (
                    existing.get("from") == row.get("from")
                    and existing.get("type") == row.get("type")
                    and existing.get("to") == row.get("to")
                ):
                    new_row = dict(row)
                    if action == "reject":
                        new_row["status"] = "vetoed"
                        new_row["status_reason"] = "rejected by Aram"
                    else:
                        new_row["status"] = "retracted"
                        new_row["status_reason"] = "taken back"
                    relation_registries[path]["relations"][index] = new_row
                    touched_relation_files.add(path)
                    changed.append(item_id)
                    run_items.append({"id": item_id, "sha256": _connection_fingerprint(new_row)})
                    break

    if relation_registries is not None:
        for path in touched_relation_files:
            writes[path] = _relation_write(path, relation_registries[path])
    if not writes and not private_changes:
        raise _refusal("nothing to take back: every item stays.", "study.take-back.nothing")
    checking = ctx.invocation == "check"
    private_applied = False
    if private_changes and not checking and request is not None:
        store = StudyStore(root)
        for exercise_id, status in private_changes:
            try:
                store.set_exercise_status(exercise_id, status)
            except (StudyStoreError, OSError) as exc:
                raise _refusal(
                    f"the private study folder could not be written: {exc}",
                    "study.take-back.private-refused",
                ) from exc
        private_applied = True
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


def kept_label(repo: Repo, item_id: str) -> dict[str, object]:
    if item_id.startswith("exercise-"):
        try:
            record = StudyStore(repo.root).exercise(item_id)
        except StudyStoreError:
            record = None
        if record is not None:
            about = str(record.get("about") or "")
            topic_label = names(repo.concepts[about])[0] if about in repo.concepts else about
            return {
                "id": item_id,
                "type": "exercise",
                "title": exercise_title(
                    record.get("number"), str(record.get("task") or ""),
                ),
                "topic": topic_label,
            }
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
    parts = item_id.split(".")
    if len(parts) == 3:
        from_id, kind, to_id = parts
        from_label = names(repo.concepts[from_id])[0] if from_id in repo.concepts else from_id
        to_label = names(repo.concepts[to_id])[0] if to_id in repo.concepts else to_id
        phrase = {"requires": "needs", "builds-on": "builds on", "derives": "gives",
                  "generalizes": "general case of", "applies-in": "used in",
                  "motivates": "leads to", "contrasts-with": "not the same as"}.get(kind, kind)
        return {
            "id": item_id, "type": "connection",
            "title": f"{from_label} {phrase} {to_label}", "topic": "",
        }
    return {"id": item_id, "type": "connection", "title": item_id, "topic": ""}


def study_kept_runs(root: Path, repo: Repo, *, before: str | None = None) -> dict[str, object]:
    receipts = receipt_documents(root)
    grouped: dict[str, dict[str, object]] = {}
    takebacks: dict[str, str] = {}
    for receipt in receipts:
        capability = receipt.get("capability")
        if capability == "study.take-back":
            meta = _receipt_meta(receipt)
            updated = meta.get("updated_ids")
            if isinstance(updated, list):
                for item_id in updated:
                    takebacks[str(item_id)] = str(receipt.get("committed_at") or "")
            continue
        if capability != "study.save":
            continue
        run = receipt_run(receipt)
        if not run or not isinstance(run.get("id"), str):
            continue
        run_id = str(run["id"])
        grouped_entry = grouped.setdefault(run_id, {
            "run_id": run_id,
            "committed_at": str(receipt.get("committed_at") or ""),
            "items": [],
            "receipts": [],
        })
        cast(list[object], grouped_entry["items"]).extend(_receipt_run_items(receipt))
        cast(list[object], grouped_entry["receipts"]).append(receipt)
    ordered = sorted(
        grouped.values(),
        key=lambda row: (str(row["committed_at"]), str(row["run_id"])),
        reverse=True,
    )
    if before is not None:
        ids = [str(row["run_id"]) for row in ordered]
        if before not in ids:
            raise _refusal(f'no kept run has the ID "{before}".', "study.kept.unknown-before")
        ordered = ordered[ids.index(before) + 1:]
    total = len(ordered)
    shown = ordered[:10]
    runs_out: list[dict[str, object]] = []
    for row in shown:
        receipts_for_run = cast(list[dict[str, object]], row["receipts"])
        source_receipt = receipts_for_run[-1]
        items = cast(list[dict[str, object]], row["items"])
        item_rows: list[dict[str, object]] = []
        stays: list[dict[str, object]] = []
        taken_dates: list[str] = []
        for item in items:
            item_id = str(item.get("id"))
            label = kept_label(repo, item_id)
            item_rows.append(label)
            if item_id in takebacks:
                taken_dates.append(takebacks[item_id])
            descriptor, stay = _item_state_for_save(
                root, repo, receipts, source_receipt, item_id, item.get("sha256"),
            )
            if stay is not None:
                stay_descriptor = {
                    **stay,
                    **({"title": label.get("title")} if stay.get("reason") == "changed" and label.get("type") == "note" else {}),
                }
                if stay.get("reason") == "changed" and stay_descriptor.get("title"):
                    stay_descriptor["text"] = f"{stay_descriptor['title']}, changed by you on {_day(str(stay.get('date')))}"
                else:
                    stay_descriptor["text"] = str(item_id)
                stays.append(stay_descriptor)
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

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
from collections.abc import Sequence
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
        if not isinstance(origin, str) or origin not in EXERCISE_ORIGINS:
            raise _item_refusal(
                'who wrote this exercise? Say "aram", "agent", "official" or '
                '"other". Unknown counts as "other".',
                index, total, "study.save.origin-unknown",
            )
        if origin in ("official", "other"):
            raise _item_refusal(
                "this exercise is from someone else and may not go into the "
                "public store. Name its place in your answer.",
                index, total, "study.save.other-origin",
            )
        solution = out.get("solution")
        solution_by = out.get("solution_by")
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


def _check_exists(
    repo: Repo, item: Item, resolved: Resolved,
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


def _exercise_label(number: object) -> str:
    if number is None:
        return "A1"
    value = str(number).strip()
    if re.fullmatch(r"[A-Z]+[1-9][0-9]*", value):
        return value
    if re.fullmatch(r"[1-9][0-9]*", value):
        return f"A{value}"
    if re.fullmatch(r"[a-z]+[1-9][0-9]*", value):
        return value.upper()
    return "A1"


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

    # 5. thrown out before
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        _check_rejected(root, repo, item, resolved, i, total)

    # 6. exists already
    seen: set[tuple[object, ...]] = set()
    for i, (item, resolved) in enumerate(zip(items, resolved_all, strict=True), 1):
        _check_exists(repo, item, resolved, i, total, seen)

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
    connection_results: list[dict[str, object]] = []
    taken_notes: set[str] = set()
    relations: dict[Path, RelationRegistry] | None = None
    touched_relation_files: set[Path] = set()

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
                {
                    "source": source_label,
                    "file": Path(info["material_relpath"]).name,
                    "pages": resolved["pages"],
                    "sha": info["sha"],
                    "also": resolved["also_texts"],
                    "words": words,
                },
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
            label = _exercise_label(item.get("number"))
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
                row: dict[str, object] = {
                    "from": from_id,
                    "type": item["kind"],
                    "to": to_id,
                    "context": item["reason"],
                    "source": info["owner"],
                    "origin": "pilot",
                    "evidence": [{
                        "source_id": info["owner"],
                        "material_relpath": info["material_relpath"],
                        "file_sha256": info["sha"],
                        "page": resolved["page_num"],
                        "quote": item["quote"],
                    }],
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
    return Result(
        {
            "ok": True,
            "run_id": run_id,
            "created_ids": created,
            "updated_ids": metadata.get("updated_ids", []),
            "notes": note_results,
            "connections": connection_results,
        },
        proposal=TransactionProposal(
            capability="study.save",
            writes=writes,
            artifact_ids=artifact_ids,
            expected_revisions=expected_revisions,
            metadata=metadata,
        ),
    )

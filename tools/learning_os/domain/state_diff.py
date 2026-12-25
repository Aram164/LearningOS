"""Record-level state comparison, invertible patching, and one-page reporting.

Diff/patch algebra adapted from TerminusDB (Apache-2.0, terminusdb @ 93ff2064:
src/core/document/diff.pl, patch.pl, apply.pl), extended with:
  - explicit AddKey / DeleteKey ops (fixing TerminusDB's key-drop -> null conflation),
  - strict scalar equality (never conflating bool with int, or int with float),
  - native ID-keyed list diffing (KeyedList) preserving exact element order,
  - GumTree-style anchor + Dice pairing for renames, reversals, replacements, and moves,
  - Helix-style grouped-by-kind summaries separating study-map compaction from semantic edits.

Pure domain module: no filesystem I/O and no imports outside ``learning_os.domain``.
"""

from __future__ import annotations

import copy
import difflib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from learning_os.domain.material_refs import MaterialReferenceError, expand_map
from learning_os.domain.snapshot import Repo

type JsonScalar = None | bool | int | float | str
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]
type RepoState = dict[str, dict[str, JsonObject]]

DIFF_OPS = frozenset({
    "Insert", "Delete", "SwapValue", "ForceValue", "AddKey", "DeleteKey",
    "CopyList", "SwapList", "PatchList", "KeepList", "KeyedList",
})

# Composite specs precede single-field fallbacks so evidence bindings key by
# (source_id, material_relpath, page) even when two pages cite the same source.
_KEY_SPEC_ORDER: tuple[str, ...] = (
    "id", "@id", "evidence", "relation", "bridge",
    "route_id", "source_id", "concept_id", "item_id", "source",
)
_TOKEN_RE = re.compile(r"[a-z0-9äöüß]+", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\]\([^)]+\.md\)")
_UNCHANGED = object()


@dataclass(frozen=True)
class PatchResult:
    ok: bool
    value: JsonValue


@dataclass(frozen=True)
class PairedChange:
    kind: str
    before_ids: tuple[str, ...]
    after_ids: tuple[str, ...]
    detail: str
    similarity: float = 1.0


@dataclass(frozen=True)
class KindSummary:
    kind: str
    before_count: int
    after_count: int
    added: int
    removed: int
    modified: int
    unchanged: int
    equal: bool
    paired: tuple[PairedChange, ...] = ()
    categories: dict[str, int] = field(default_factory=dict)
    field_changes: dict[str, int] = field(default_factory=dict)
    highlights: tuple[str, ...] = ()
    added_ids: tuple[str, ...] = ()
    removed_ids: tuple[str, ...] = ()
    modified_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ComparisonReport:
    equal: bool
    kinds: tuple[KindSummary, ...]
    total_changes: int
    semantic_changes: int
    compaction_only_changes: int
    unnamed_changes: int = 0


# ---------------------------------------------------------------------------
# Strict equality, JSON normalization, cost, and subdocument keying
# ---------------------------------------------------------------------------


def diff_op(obj: JsonValue) -> str | None:
    if isinstance(obj, dict):
        op = obj.get("@op")
        if isinstance(op, str) and op in DIFF_OPS:
            return op
    return None


def values_equal(v1: JsonValue, v2: JsonValue) -> bool:
    """Exact type-preserving equality (True != 1, 1 != 1.0, missing key != None)."""
    if type(v1) is not type(v2):
        return False
    if isinstance(v1, dict):
        assert isinstance(v2, dict)
        return len(v1) == len(v2) and v1.keys() == v2.keys() and all(values_equal(v1[k], v2[k]) for k in v1)
    if isinstance(v1, list):
        assert isinstance(v2, list)
        return len(v1) == len(v2) and all(values_equal(a, b) for a, b in zip(v1, v2, strict=True))
    return v1 == v2


def states_equal(s1: RepoState, s2: RepoState) -> bool:
    if s1.keys() != s2.keys():
        return False
    return all(
        s1[f].keys() == s2[f].keys() and all(values_equal(s1[f][k], s2[f][k]) for k in s1[f])
        for f in s1
    )


def _coerce_json(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _coerce_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_coerce_json(x) for x in value]
    return str(value)


def _coerce_object(value: object) -> JsonObject:
    raw = _coerce_json(value)
    return raw if isinstance(raw, dict) else {"value": raw}


def _json_size(obj: JsonValue) -> int:
    if isinstance(obj, dict):
        return sum(_json_size(v) + 1 for v in obj.values())
    if isinstance(obj, list):
        return sum(_json_size(x) + 1 for x in obj)
    return 1


def patch_cost(patch: JsonValue) -> int:
    if isinstance(patch, list):
        return sum(patch_cost(x) for x in patch)
    if not isinstance(patch, dict):
        return 0
    op = diff_op(patch)
    if op is None:
        return sum(patch_cost(v) for v in patch.values())
    if op in ("ForceValue", "KeepList"):
        return 1
    if op in ("Insert", "Delete", "AddKey", "DeleteKey"):
        key = {"Insert": "@insert", "Delete": "@delete", "AddKey": "@after", "DeleteKey": "@before"}[op]
        return _json_size(patch.get(key)) + 1
    if op == "SwapValue":
        return _json_size(patch.get("@before")) + _json_size(patch.get("@after")) + 1
    if op == "CopyList":
        return patch_cost(patch.get("@rest")) + 1
    if op == "SwapList":
        return _json_size(patch.get("@before")) + _json_size(patch.get("@after")) + patch_cost(patch.get("@rest")) + 1
    if op == "PatchList":
        sub = patch.get("@patch")
        return (sum(patch_cost(p) for p in sub) if isinstance(sub, list) else 0) + patch_cost(patch.get("@rest")) + 2
    if op == "KeyedList":
        rem, add, ch = patch.get("@removed"), patch.get("@added"), patch.get("@changed")
        return (
            2
            + (sum(_json_size(v) + 1 for v in rem.values()) if isinstance(rem, dict) else 0)
            + (sum(_json_size(v) + 1 for v in add.values()) if isinstance(add, dict) else 0)
            + (sum(patch_cost(v) + 1 for v in ch.values()) if isinstance(ch, dict) else 0)
        )
    return 1


def _extract_key(item: JsonValue, spec: str) -> str | None:
    if not isinstance(item, dict):
        return None
    if spec == "evidence":
        sid, rel, page = item.get("source_id"), item.get("material_relpath"), item.get("page")
        return f"{sid}|{rel}|{page}" if isinstance(sid, str) and sid and isinstance(rel, str) and rel and type(page) is int else None
    if spec in ("relation", "bridge"):
        mid = "type" if spec == "relation" else "kind"
        parts = (item.get("from"), item.get(mid), item.get("to"))
        return f"{parts[0]}|{parts[1]}|{parts[2]}" if all(isinstance(x, str) and x for x in parts) else None
    val = item.get(spec)
    return val if isinstance(val, str) and val != "" else None


def _unique_keys(items: list[JsonValue], spec: str) -> list[str] | None:
    keys: list[str] = []
    seen: set[str] = set()
    for item in items:
        k = _extract_key(item, spec)
        if k is None or k in seen:
            return None
        seen.add(k)
        keys.append(k)
    return keys


def _detect_key_spec(before: list[JsonValue], after: list[JsonValue]) -> tuple[str, list[str], list[str]] | None:
    if not before and not after:
        return None
    for spec in _KEY_SPEC_ORDER:
        bk = _unique_keys(before, spec)
        if bk is not None:
            ak = _unique_keys(after, spec)
            if ak is not None:
                return spec, bk, ak
    return None


# ---------------------------------------------------------------------------
# Diff, patch application, and inversion
# ---------------------------------------------------------------------------


def diff_value(before: JsonValue, after: JsonValue) -> JsonValue | None:
    """Return the exact diff transforming ``before`` into ``after``, or None if equal."""
    res = _diff_inner(before, after)
    return None if res is _UNCHANGED else res  # type: ignore[return-value]


def _diff_inner(before: JsonValue, after: JsonValue) -> object:
    if values_equal(before, after):
        return _UNCHANGED
    if isinstance(before, dict) and isinstance(after, dict):
        if diff_op(before) is not None or diff_op(after) is not None:
            return {"@op": "SwapValue", "@before": copy.deepcopy(before), "@after": copy.deepcopy(after)}
        out: JsonObject = {}
        for key in sorted(set(before) | set(after)):
            if key in before and key in after:
                sub = _diff_inner(before[key], after[key])
                if sub is not _UNCHANGED:
                    out[key] = sub  # type: ignore[assignment]
            elif key in before:
                out[key] = {"@op": "DeleteKey", "@before": copy.deepcopy(before[key])}
            else:
                out[key] = {"@op": "AddKey", "@after": copy.deepcopy(after[key])}
        return out if out else _UNCHANGED
    if isinstance(before, list) and isinstance(after, list):
        return _diff_list(before, after)
    return {"@op": "SwapValue", "@before": copy.deepcopy(before), "@after": copy.deepcopy(after)}


def _diff_list(before: list[JsonValue], after: list[JsonValue]) -> JsonObject:
    keyed = _detect_key_spec(before, after)
    if keyed is not None:
        spec, bkeys, akeys = keyed
        bmap = dict(zip(bkeys, before, strict=True))
        amap = dict(zip(akeys, after, strict=True))
        removed: JsonObject = {k: copy.deepcopy(bmap[k]) for k in bkeys if k not in amap}
        added: JsonObject = {k: copy.deepcopy(amap[k]) for k in akeys if k not in bmap}
        changed: JsonObject = {}
        for k in akeys:
            if k in bmap:
                sub = _diff_inner(bmap[k], amap[k])
                if sub is not _UNCHANGED:
                    changed[k] = sub  # type: ignore[assignment]
        patch: JsonObject = {"@op": "KeyedList", "@key": spec}
        if removed:
            patch["@removed"] = removed
        if added:
            patch["@added"] = added
        if changed:
            patch["@changed"] = changed
        if bkeys != akeys:
            patch["@order_before"] = list(bkeys)
            patch["@order_after"] = list(akeys)
        return patch

    bh = [json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")) for x in before]
    ah = [json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")) for x in after]
    opcodes = difflib.SequenceMatcher(None, bh, ah, autojunk=False).get_opcodes()
    if opcodes and opcodes[-1][0] == "equal":
        opcodes = opcodes[:-1]
    if not opcodes:
        return {"@op": "KeepList"}
    node: JsonObject = {"@op": "KeepList"}
    for tag, i1, i2, j1, j2 in reversed(opcodes):
        if tag == "equal":
            node = {"@op": "CopyList", "@to": i2 - i1, "@rest": node}
        elif tag == "insert":
            node = {"@op": "SwapList", "@before": [], "@after": copy.deepcopy(after[j1:j2]), "@rest": node}
        elif tag == "delete":
            node = {"@op": "SwapList", "@before": copy.deepcopy(before[i1:i2]), "@after": [], "@rest": node}
        else:
            b_seg, a_seg = before[i1:i2], after[j1:j2]
            swap_cand: JsonObject = {"@op": "SwapList", "@before": copy.deepcopy(b_seg), "@after": copy.deepcopy(a_seg), "@rest": node}
            if len(b_seg) == len(a_seg) and all(isinstance(x, (dict, list)) and isinstance(y, (dict, list)) for x, y in zip(b_seg, a_seg, strict=True)):
                elem_p: list[JsonValue] = [
                    {} if (sub := _diff_inner(x, y)) is _UNCHANGED else sub  # type: ignore[misc]
                    for x, y in zip(b_seg, a_seg, strict=True)
                ]
                patch_cand: JsonObject = {"@op": "PatchList", "@patch": elem_p, "@rest": node}
                node = patch_cand if patch_cost(patch_cand) < patch_cost(swap_cand) else swap_cand
            else:
                node = swap_cand
    return node


def _conflict(expected: JsonValue, found: JsonValue, incoming: JsonValue | None = None) -> JsonObject:
    out: JsonObject = {"@op": "Conflict", "@expected": copy.deepcopy(expected), "@found": copy.deepcopy(found)}
    if incoming is not None:
        out["@incoming"] = copy.deepcopy(incoming)
    return out


def _append_list_results(r1: PatchResult, r2: PatchResult) -> PatchResult:
    v1, v2 = r1.value, r2.value
    assert isinstance(v1, list) and isinstance(v2, list)
    if r1.ok and r2.ok:
        return PatchResult(True, [*v1, *v2])
    left: list[JsonValue] = [None] * len(v1) if r1.ok else v1
    right: list[JsonValue] = [None] * len(v2) if r2.ok else v2
    return PatchResult(False, [*left, *right])


def apply_value_patch(patch: JsonValue, before: JsonValue, *, match_final_state: bool = False) -> PatchResult:
    """Apply a value patch to ``before``; never silently overwrites on mismatch."""
    op = diff_op(patch)
    if op is not None:
        assert isinstance(patch, dict)
        return _apply_op(op, patch, before, match_final_state=match_final_state)
    if isinstance(patch, dict):
        if not isinstance(before, dict):
            return PatchResult(False, _conflict(patch, before))
        out: JsonObject = {}
        conflicts: JsonObject = {}
        for k in sorted(set(before) | set(patch)):
            if k not in patch:
                out[k] = copy.deepcopy(before[k])
                continue
            kp = patch[k]
            kop = diff_op(kp)
            if kop == "AddKey":
                assert isinstance(kp, dict)
                target = kp["@after"]
                if k in before:
                    if match_final_state and values_equal(before[k], target):
                        out[k] = copy.deepcopy(before[k])
                    else:
                        conflicts[k] = {"@op": "InsertConflict", "@found": copy.deepcopy(before[k]), "@incoming": copy.deepcopy(target)}
                else:
                    out[k] = copy.deepcopy(target)
            elif kop == "DeleteKey":
                assert isinstance(kp, dict)
                expected = kp["@before"]
                if k not in before:
                    if not match_final_state:
                        conflicts[k] = {"@op": "DeleteConflict", "@expected": copy.deepcopy(expected)}
                elif not values_equal(before[k], expected):
                    conflicts[k] = _conflict(expected, before[k])
            elif k not in before:
                conflicts[k] = {"@op": "DeleteEditConflict", "@key": k, "@deleted_by": "ours"}
            else:
                sub_res = apply_value_patch(kp, before[k], match_final_state=match_final_state)
                if sub_res.ok:
                    out[k] = sub_res.value
                else:
                    conflicts[k] = sub_res.value
        return PatchResult(False, conflicts) if conflicts else PatchResult(True, out)
    if isinstance(patch, list):
        if not isinstance(before, list) or len(patch) != len(before):
            return PatchResult(False, _conflict(patch, before))
        results = [apply_value_patch(p, el, match_final_state=match_final_state) for p, el in zip(patch, before, strict=True)]
        if all(r.ok for r in results):
            return PatchResult(True, [r.value for r in results])
        return PatchResult(False, [None if r.ok else r.value for r in results])
    return PatchResult(True, copy.deepcopy(before)) if values_equal(before, patch) else PatchResult(False, _conflict(patch, before))


def _apply_op(op: str, patch: JsonObject, original: JsonValue, *, match_final_state: bool) -> PatchResult:
    if op == "ForceValue":
        return PatchResult(True, copy.deepcopy(patch["@after"]))
    if op == "SwapValue":
        exp, aft = patch["@before"], patch["@after"]
        if (match_final_state and values_equal(original, aft)) or values_equal(original, exp):
            return PatchResult(True, copy.deepcopy(aft))
        return PatchResult(False, _conflict(exp, original, aft))
    if not isinstance(original, list):
        return PatchResult(False, _conflict(patch, original))
    if op == "KeepList":
        return PatchResult(True, copy.deepcopy(original))
    if op == "CopyList":
        to = patch.get("@to")
        if type(to) is not int or to < 0 or len(original) < to:
            return PatchResult(False, _conflict(patch, original))
        rest = apply_value_patch(patch["@rest"], original[to:], match_final_state=match_final_state)
        return _append_list_results(PatchResult(True, copy.deepcopy(original[:to])), rest)
    if op == "SwapList":
        b_pre, a_pre = patch.get("@before"), patch.get("@after")
        if not isinstance(b_pre, list) or not isinstance(a_pre, list) or len(original) < len(b_pre):
            return PatchResult(False, _conflict(patch, original))
        orig_pre, orig_suf = original[: len(b_pre)], original[len(b_pre) :]
        if values_equal(orig_pre, b_pre) or (match_final_state and len(b_pre) > 0 and values_equal(orig_pre, a_pre)):
            pre_res = PatchResult(True, copy.deepcopy(a_pre))
        else:
            pre_res = PatchResult(False, [_conflict(b_pre, orig_pre, a_pre)])
        return _append_list_results(pre_res, apply_value_patch(patch["@rest"], orig_suf, match_final_state=match_final_state))
    if op == "PatchList":
        sub = patch.get("@patch")
        if not isinstance(sub, list) or len(original) < len(sub):
            return PatchResult(False, _conflict(patch, original))
        pre_res = apply_value_patch(sub, original[: len(sub)], match_final_state=match_final_state)
        suf_res = apply_value_patch(patch["@rest"], original[len(sub) :], match_final_state=match_final_state)
        return _append_list_results(pre_res, suf_res)
    if op == "KeyedList":
        return _apply_keyed_list(patch, original, match_final_state=match_final_state)
    return PatchResult(False, _conflict(patch, original))


def _apply_keyed_list(patch: JsonObject, original: list[JsonValue], *, match_final_state: bool) -> PatchResult:
    spec = patch.get("@key")
    removed_raw, added_raw, changed_raw = patch.get("@removed", {}), patch.get("@added", {}), patch.get("@changed", {})
    if not (isinstance(spec, str) and isinstance(removed_raw, dict) and isinstance(added_raw, dict) and isinstance(changed_raw, dict)):
        return PatchResult(False, _conflict(patch, original))
    cur_keys = _unique_keys(original, spec)
    if cur_keys is None:
        return PatchResult(False, _conflict(patch, original))
    cur_map = dict(zip(cur_keys, original, strict=True))
    order_before, order_after = patch.get("@order_before"), patch.get("@order_after")

    if match_final_state and isinstance(order_after, list) and cur_keys == order_after:
        if (
            all(rk not in cur_map for rk in removed_raw)
            and all(ak in cur_map and values_equal(cur_map[ak], av) for ak, av in added_raw.items())
            and all(
                ck in cur_map and (r := apply_value_patch(cp, cur_map[ck], match_final_state=True)).ok and values_equal(r.value, cur_map[ck])
                for ck, cp in changed_raw.items()
            )
        ):
            return PatchResult(True, copy.deepcopy(original))

    conflicts: JsonObject = {}
    if isinstance(order_before, list) and cur_keys != order_before:
        conflicts["@order"] = _conflict(order_before, list(cur_keys), order_after)
    next_map: dict[str, JsonValue] = {k: copy.deepcopy(v) for k, v in cur_map.items()}
    for rk, expected in removed_raw.items():
        if rk not in cur_map:
            if not match_final_state:
                conflicts[rk] = {"@op": "DeleteConflict", "@id_does_not_exists": rk}
        elif not values_equal(cur_map[rk], expected):
            conflicts[rk] = {"@op": "DeleteEditConflict", "@id": rk, "@deleted_by": "theirs"}
        else:
            del next_map[rk]
    for ak, ins in added_raw.items():
        if ak in next_map:
            if not (match_final_state and values_equal(next_map[ak], ins)):
                conflicts[ak] = {"@op": "InsertConflict", "@id_already_exists": ak}
        else:
            next_map[ak] = copy.deepcopy(ins)
    for ck, sub_p in changed_raw.items():
        if ck not in next_map:
            conflicts[ck] = {"@op": "DeleteEditConflict", "@id": ck, "@deleted_by": "ours"}
            continue
        sub_res = apply_value_patch(sub_p, next_map[ck], match_final_state=match_final_state)
        if sub_res.ok:
            next_map[ck] = sub_res.value
        else:
            conflicts[ck] = sub_res.value
    if conflicts:
        return PatchResult(False, conflicts)
    if isinstance(order_after, list):
        target_keys = [k for k in order_after if isinstance(k, str)]
        if len(target_keys) != len(next_map) or set(target_keys) != set(next_map):
            return PatchResult(False, _conflict(order_after, list(next_map)))
        return PatchResult(True, [next_map[k] for k in target_keys])
    return PatchResult(True, [next_map[k] for k in cur_keys if k in next_map])


def invert_value_patch(patch: JsonValue) -> JsonValue:
    """Invert an exact value patch so ``after + invert(patch) == before``."""
    op = diff_op(patch)
    if op is not None:
        assert isinstance(patch, dict)
        if op == "SwapValue":
            return {"@op": "SwapValue", "@before": copy.deepcopy(patch["@after"]), "@after": copy.deepcopy(patch["@before"])}
        if op == "AddKey":
            return {"@op": "DeleteKey", "@before": copy.deepcopy(patch["@after"])}
        if op == "DeleteKey":
            return {"@op": "AddKey", "@after": copy.deepcopy(patch["@before"])}
        if op == "Insert":
            return {"@op": "Delete", "@delete": copy.deepcopy(patch["@insert"])}
        if op == "Delete":
            return {"@op": "Insert", "@insert": copy.deepcopy(patch["@delete"])}
        if op == "KeepList":
            return {"@op": "KeepList"}
        if op == "CopyList":
            return {"@op": "CopyList", "@to": patch["@to"], "@rest": invert_value_patch(patch["@rest"])}
        if op == "SwapList":
            return {"@op": "SwapList", "@before": copy.deepcopy(patch["@after"]), "@after": copy.deepcopy(patch["@before"]), "@rest": invert_value_patch(patch["@rest"])}
        if op == "PatchList":
            sub = patch["@patch"]
            assert isinstance(sub, list)
            return {"@op": "PatchList", "@patch": [invert_value_patch(p) for p in sub], "@rest": invert_value_patch(patch["@rest"])}
        if op == "KeyedList":
            inv: JsonObject = {"@op": "KeyedList", "@key": patch["@key"]}
            if "@added" in patch:
                inv["@removed"] = copy.deepcopy(patch["@added"])
            if "@removed" in patch:
                inv["@added"] = copy.deepcopy(patch["@removed"])
            if isinstance(patch.get("@changed"), dict):
                ch = patch["@changed"]
                assert isinstance(ch, dict)
                inv["@changed"] = {k: invert_value_patch(v) for k, v in ch.items()}
            if "@order_before" in patch and "@order_after" in patch:
                inv["@order_before"] = copy.deepcopy(patch["@order_after"])
                inv["@order_after"] = copy.deepcopy(patch["@order_before"])
            return inv
        raise ValueError(f"cannot invert non-reversible op {op!r}")
    if isinstance(patch, dict):
        return {k: invert_value_patch(v) for k, v in patch.items()}
    if isinstance(patch, list):
        return [invert_value_patch(x) for x in patch]
    return copy.deepcopy(patch)


# ---------------------------------------------------------------------------
# Repo projection & whole-state diff / apply / invert
# ---------------------------------------------------------------------------


def _insert_unique(bucket: dict[str, JsonObject], base_key: str, record: JsonObject) -> None:
    key, idx = base_key, 2
    while key in bucket:
        key = f"{base_key}#{idx}"
        idx += 1
    bucket[key] = record


def state_from_repo(
    repo: Repo,
    *,
    extra_families: Mapping[str, Mapping[str, JsonObject]] | None = None,
) -> RepoState:
    """Project every authored record family in a loaded ``Repo`` into a uniform ID-keyed state."""
    relations: dict[str, JsonObject] = {}
    for row in repo.relations:
        _insert_unique(relations, f"{row.get('from', '')}|{row.get('type', '')}|{row.get('to', '')}", _coerce_object(row))
    bridges: dict[str, JsonObject] = {}
    for row in repo.ability_bridges:
        _insert_unique(bridges, f"{row.get('from', '')}|{row.get('kind', '')}|{row.get('to', '')}", _coerce_object(row))
    singletons: dict[str, JsonObject] = {}
    if repo.coordination is not None:
        singletons["coordination"] = {"meta": _coerce_object(repo.coordination.meta), "body": str(repo.coordination.body)}
    if repo.resume_pointer is not None:
        singletons["resume_pointer"] = _coerce_object(repo.resume_pointer)
    if repo.quarantined_workspace_ids:
        singletons["quarantine"] = {"workspace_ids": [str(x) for x in sorted(repo.quarantined_workspace_ids)]}

    def _rel(p: object) -> str:
        from pathlib import Path
        assert isinstance(p, Path)
        return p.relative_to(repo.root).as_posix() if p.is_relative_to(repo.root) else p.as_posix()

    state: RepoState = {
        "concepts": {k: _coerce_object(v) for k, v in sorted(repo.concepts.items())},
        "relations": relations,
        "abilities": {k: _coerce_object(v) for k, v in sorted(repo.abilities.items())},
        "ability_bridges": bridges,
        "sources": {k: _coerce_object(v) for k, v in sorted(repo.sources.items())},
        "collections": {k: _coerce_object(v) for k, v in sorted(repo.collections.items())},
        "thematic_groups": {k: _coerce_object(v) for k, v in sorted(repo.thematic_groups.items())},
        "topics": {k: _coerce_object(v) for k, v in sorted(repo.topics.items())},
        "project_aliases": {k: {"target": str(v)} for k, v in sorted(repo.project_aliases.items())},
        "programs": {k: _coerce_object(v.data) for k, v in sorted(repo.programs.items())},
        "modules": {k: _coerce_object(v) for k, v in sorted(repo.modules.items())},
        "module_source_maps": {k: _coerce_object(v) for k, v in sorted(repo.module_source_maps.items())},
        "unit_material_syntheses": {k: _coerce_object(v) for k, v in sorted(repo.unit_material_syntheses.items())},
        "units": {k: {"module_id": str(v.module_id), "data": _coerce_object(v.data)} for k, v in sorted(repo.units.items())},
        "study_maps": {
            k: {"module_id": str(v.module_id), "unit_id": str(v.unit_id), "data": _coerce_object(v.authored_data if v.authored_data is not None else v.data)}
            for k, v in sorted(repo.study_maps.items())
        },
        "notes": {k: {"relpath": _rel(v.path), "meta": _coerce_object(v.meta), "body": str(v.body)} for k, v in sorted(repo.notes.items())},
        "garden_notes": {_rel(g.path): {"body": str(g.body), "tags": [str(t) for t in g.tags]} for g in sorted(repo.garden_notes, key=lambda item: item.path.as_posix())},
        "workspaces": {
            k: {"relpath": _rel(v.path), "archived": bool(v.archived), "meta": _coerce_object(v.meta), "body": str(v.body)}
            for k, v in sorted(repo.workspaces.items())
        },
        "singletons": singletons,
    }
    if extra_families:
        for fam, rows in sorted(extra_families.items()):
            state[fam] = {rid: _coerce_object(rec) for rid, rec in sorted(rows.items())}
    return state


def diff_states(before: RepoState, after: RepoState) -> dict[str, dict[str, JsonObject]]:
    out: dict[str, dict[str, JsonObject]] = {}
    for family in sorted(set(before) | set(after)):
        b_fam, a_fam = before.get(family, {}), after.get(family, {})
        fam_diffs: dict[str, JsonObject] = {}
        for rid in sorted(set(b_fam) | set(a_fam)):
            if rid not in a_fam:
                fam_diffs[rid] = {"@op": "Delete", "@delete": copy.deepcopy(b_fam[rid])}
            elif rid not in b_fam:
                fam_diffs[rid] = {"@op": "Insert", "@insert": copy.deepcopy(a_fam[rid])}
            elif (d := diff_value(b_fam[rid], a_fam[rid])) is not None:
                assert isinstance(d, dict)
                fam_diffs[rid] = d
        if fam_diffs:
            out[family] = fam_diffs
    return out


def apply_state_patch(
    state: RepoState,
    state_patch: Mapping[str, Mapping[str, JsonObject]],
    *,
    match_final_state: bool = False,
) -> tuple[RepoState, list[JsonObject]]:
    out: RepoState = copy.deepcopy(state)
    conflicts: list[JsonObject] = []
    for family in sorted(state_patch):
        bucket = out.setdefault(family, {})
        for rid, patch in sorted(state_patch[family].items()):
            op = diff_op(patch)
            if op == "Delete":
                if rid not in bucket:
                    if not match_final_state:
                        conflicts.append({"@op": "DeleteConflict", "family": family, "id": rid})
                elif not values_equal(bucket[rid], patch["@delete"]):
                    conflicts.append({"@op": "DeleteEditConflict", "family": family, "id": rid, "@deleted_by": "theirs"})
                else:
                    del bucket[rid]
            elif op == "Insert":
                ins = patch["@insert"]
                assert isinstance(ins, dict)
                if rid in bucket:
                    if not (match_final_state and values_equal(bucket[rid], ins)):
                        conflicts.append({"@op": "InsertConflict", "family": family, "id": rid})
                else:
                    bucket[rid] = copy.deepcopy(ins)
            elif rid not in bucket:
                conflicts.append({"@op": "DeleteEditConflict", "family": family, "id": rid, "@deleted_by": "ours"})
            else:
                res = apply_value_patch(patch, bucket[rid], match_final_state=match_final_state)
                if res.ok and isinstance(res.value, dict):
                    bucket[rid] = res.value
                else:
                    conflicts.append({"family": family, "id": rid, "conflict": res.value})
    return out, conflicts


def invert_state_patch(state_patch: Mapping[str, Mapping[str, JsonObject]]) -> dict[str, dict[str, JsonObject]]:
    out: dict[str, dict[str, JsonObject]] = {}
    for family, fam_patch in state_patch.items():
        inv_fam: dict[str, JsonObject] = {}
        for rid, patch in fam_patch.items():
            inv = invert_value_patch(patch)
            assert isinstance(inv, dict)
            inv_fam[rid] = inv
        if inv_fam:
            out[family] = inv_fam
    return out


# ---------------------------------------------------------------------------
# GumTree move / rename / reversal pairing & Helix-style reporting
# ---------------------------------------------------------------------------


def _dice(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    return 0.0 if (not a or not b) else (2.0 * len(a & b)) / (len(a) + len(b))


def _tokens(text: object) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN_RE.finditer(text)} if isinstance(text, str) else set()


def _concept_features(rec: JsonObject) -> set[str]:
    feats = {f"lbl:{t}" for t in _tokens(rec.get("label"))} | {f"d:{t}" for t in _tokens(rec.get("description"))}
    if isinstance(als := rec.get("aliases"), list):
        for al in als:
            feats.update(f"al:{t}" for t in _tokens(al))
    if isinstance(tps := rec.get("topics"), list):
        feats.update(f"tp:{tp}" for tp in tps if isinstance(tp, str))
    return feats


def _note_features(rec: JsonObject) -> set[str]:
    feats: set[str] = set()
    meta = rec.get("meta")
    if isinstance(meta, dict):
        feats.update(f"t:{t}" for t in _tokens(meta.get("title")))
        for f in ("concepts", "sources"):
            vals = meta.get(f)
            if isinstance(vals, list):
                feats.update(f"{f}:{v}" for v in vals if isinstance(v, str))
    if isinstance(body := rec.get("body"), str):
        feats.update(f"ln:{s}" for ln in body.splitlines() if len(s := ln.strip()) >= 8)
    return feats


def _mutual_best_pairs(
    removed_feats: dict[str, set[str]],
    added_feats: dict[str, set[str]],
    *,
    min_dice: float,
    anchors: Sequence[tuple[str, str]] = (),
) -> list[tuple[str, str, float]]:
    paired: list[tuple[str, str, float]] = []
    used_r: set[str] = set()
    used_a: set[str] = set()
    for r_id, a_id in anchors:
        if r_id in removed_feats and a_id in added_feats and r_id not in used_r and a_id not in used_a:
            paired.append((r_id, a_id, 1.0))
            used_r.add(r_id)
            used_a.add(a_id)
    rem_left = [k for k in sorted(removed_feats) if k not in used_r]
    add_left = [k for k in sorted(added_feats) if k not in used_a]
    best_r: dict[str, tuple[str, float]] = {}
    best_a: dict[str, tuple[str, float]] = {}
    for r_id in rem_left:
        for a_id in add_left:
            s = _dice(removed_feats[r_id], added_feats[a_id])
            if s >= min_dice:
                if r_id not in best_r or s > best_r[r_id][1]:
                    best_r[r_id] = (a_id, s)
                if a_id not in best_a or s > best_a[a_id][1]:
                    best_a[a_id] = (r_id, s)
    for r_id, (a_id, s) in sorted(best_r.items()):
        if best_a.get(a_id, ("", -1.0))[0] == r_id:
            paired.append((r_id, a_id, round(s, 3)))
    return paired


def _moved_keys_in_order(order_before: list[str], order_after: list[str]) -> list[str]:
    pos = {k: i for i, k in enumerate(order_before)}
    surv = [k for k in order_after if k in pos]
    if len(surv) <= 1:
        return []
    seq = [pos[k] for k in surv]
    n = len(seq)
    dp, prev = [1] * n, [-1] * n
    for i in range(n):
        for j in range(i):
            if seq[j] < seq[i] and dp[j] + 1 > dp[i]:
                dp[i], prev[i] = dp[j] + 1, j
    end = max(range(n), key=lambda idx: dp[idx])
    lis: set[int] = set()
    while end != -1:
        lis.add(end)
        end = prev[end]
    return [surv[i] for i in range(n) if i not in lis]


def _count_evidence_page_corrections(ev_patch: JsonValue) -> tuple[int, list[str]]:
    if not isinstance(ev_patch, dict):
        return 0, []
    op = diff_op(ev_patch)
    count = 0
    details: list[str] = []
    if op == "KeyedList":
        changed = ev_patch.get("@changed")
        if isinstance(changed, dict):
            for k, sub in changed.items():
                if isinstance(sub, dict) and isinstance(page_p := sub.get("page"), dict):
                    count += 1
                    details.append(f"{k} p.{page_p.get('@before')} -> p.{page_p.get('@after')}")
        rem, add = ev_patch.get("@removed"), ev_patch.get("@added")
        if isinstance(rem, dict) and isinstance(add, dict):
            by_r: dict[tuple[str, str], list[JsonObject]] = defaultdict(list)
            by_a: dict[tuple[str, str], list[JsonObject]] = defaultdict(list)
            for v in rem.values():
                if isinstance(v, dict):
                    by_r[(str(v.get("source_id", "")), str(v.get("material_relpath", "")))].append(v)
            for v in add.values():
                if isinstance(v, dict):
                    by_a[(str(v.get("source_id", "")), str(v.get("material_relpath", "")))].append(v)
            for fkey, rrows in sorted(by_r.items()):
                arows = by_a.get(fkey, [])
                if len(rrows) == 1 and len(arows) == 1 and rrows[0].get("page") != arows[0].get("page"):
                    count += 1
                    details.append(f"{fkey[1]} p.{rrows[0].get('page')} -> p.{arows[0].get('page')}")
    elif op == "CopyList":
        return _count_evidence_page_corrections(ev_patch.get("@rest"))
    elif op == "PatchList":
        sub_list = ev_patch.get("@patch")
        if isinstance(sub_list, list):
            for el in sub_list:
                if isinstance(el, dict) and isinstance(page_p := el.get("page"), dict):
                    count += 1
                    details.append(f"p.{page_p.get('@before')} -> p.{page_p.get('@after')}")
        rc, rd = _count_evidence_page_corrections(ev_patch.get("@rest"))
        return count + rc, details + rd
    return count, details


def _classify_note_body(old_body: str, new_body: str) -> str:
    if _dice(_tokens(old_body), _tokens(new_body)) < 0.45:
        return "body replaced"
    old_lines = {s for ln in old_body.splitlines() if (s := ln.strip().lstrip(">").strip())}
    new_lines = {s for ln in new_body.splitlines() if (s := ln.strip().lstrip(">").strip())}
    added_form = ("- **Shows:**" in new_body and "- **Shows:**" not in old_body) or ("## Sources" in new_body and "## Sources" not in old_body)
    converted_callout = "<details>" in old_body and "> [!success]-" in new_body and "<details>" not in new_body
    added_callout = "> [!success]-" in new_body and "> [!success]-" not in old_body
    added_links = len(_MD_LINK_RE.findall(new_body)) > len(_MD_LINK_RE.findall(old_body))
    if added_form and (converted_callout or added_callout):
        return "note form + callouts reformatted"
    if added_form:
        return "note form added"
    if converted_callout and added_links:
        return "callouts + links updated"
    if converted_callout:
        return "solution callouts updated"
    if added_links:
        return "cross-links updated"
    return "body restructured" if _dice(old_lines, new_lines) < 0.50 else "body edited"


def _walk_changed_leaf_keys(patch: JsonValue, out: Counter[str], prefix: str = "") -> None:
    if isinstance(patch, list):
        for el in patch:
            _walk_changed_leaf_keys(el, out, prefix)
        return
    if not isinstance(patch, dict):
        return
    op = diff_op(patch)
    if op == "KeyedList":
        if prefix and ("@added" in patch or "@removed" in patch or "@order_after" in patch):
            out[prefix] += 1
        if isinstance(ch := patch.get("@changed"), dict):
            for sub in ch.values():
                _walk_changed_leaf_keys(sub, out, prefix)
        return
    if op == "CopyList":
        _walk_changed_leaf_keys(patch.get("@rest"), out, prefix)
        return
    if op == "PatchList":
        _walk_changed_leaf_keys(patch.get("@patch"), out, prefix)
        _walk_changed_leaf_keys(patch.get("@rest"), out, prefix)
        return
    if op == "SwapList":
        if prefix:
            out[prefix] += 1
        _walk_changed_leaf_keys(patch.get("@rest"), out, prefix)
        return
    if op is not None:
        if op != "KeepList" and prefix:
            out[prefix] += 1
        return
    for k, v in patch.items():
        step = f"{prefix}.{k}" if prefix else k
        vop = diff_op(v)
        if vop in ("SwapValue", "AddKey", "DeleteKey", "ForceValue"):
            out[step] += 1
        elif vop in ("KeyedList", "CopyList", "PatchList", "SwapList") or isinstance(v, (dict, list)):
            _walk_changed_leaf_keys(v, out, step)


def _summarize_concepts(
    b_fam: dict[str, JsonObject], a_fam: dict[str, JsonObject], f_patch: Mapping[str, JsonObject],
    added_ids: list[str], removed_ids: list[str], modified_ids: list[str],
    paired: list[PairedChange], categories: Counter[str], field_changes: Counter[str],
    highlights: list[str], concept_rename_map: dict[str, str],
) -> None:
    for cid in modified_ids:
        p = f_patch[cid]
        if isinstance(lbl := p.get("label"), dict):
            paired.append(PairedChange("renamed", (cid,), (cid,), f"{cid}: {lbl.get('@before')!r} -> {lbl.get('@after')!r}"))
            categories["renamed"] += 1
            highlights.append(f"renamed {cid}: {lbl.get('@before')} -> {lbl.get('@after')}")
        if "description" in p:
            categories["description added" if diff_op(p["description"]) == "AddKey" else "description revised"] += 1
        if "aliases" in p:
            categories["aliases changed"] += 1
        if "topics" in p:
            categories["topics changed"] += 1
        if "description_evidence" in p:
            pc, pdet = _count_evidence_page_corrections(p["description_evidence"])
            if pc:
                categories["page corrected"] += pc
                highlights.extend(f"{cid}: {d}" for d in pdet[:2])
        for fk in p:
            field_changes[fk] += 1
    if removed_ids and added_ids:
        anchors = [
            (rid, aid) for rid in removed_ids for aid in added_ids
            if (isinstance(rl := b_fam[rid].get("label"), str) and rl and rl == a_fam[aid].get("label"))
            or (isinstance(rd := b_fam[rid].get("description"), str) and len(rd) >= 20 and rd == a_fam[aid].get("description"))
        ]
        for rid, aid, sim in _mutual_best_pairs(
            {rid: _concept_features(b_fam[rid]) for rid in removed_ids},
            {aid: _concept_features(a_fam[aid]) for aid in added_ids},
            min_dice=0.50, anchors=anchors,
        ):
            concept_rename_map[rid] = aid
            paired.append(PairedChange("renamed", (rid,), (aid,), f"{rid} -> {aid}", sim))
            categories["renamed (id changed)"] += 1
            highlights.append(f"renamed id {rid} -> {aid}")


def _summarize_relations(
    b_fam: dict[str, JsonObject], a_fam: dict[str, JsonObject], f_patch: Mapping[str, JsonObject],
    added_ids: list[str], removed_ids: list[str], modified_ids: list[str],
    paired: list[PairedChange], categories: Counter[str], field_changes: Counter[str],
    highlights: list[str], concept_rename_map: dict[str, str],
) -> None:
    rem_by_pair: dict[frozenset[str], list[str]] = defaultdict(list)
    add_by_pair: dict[frozenset[str], list[str]] = defaultdict(list)
    for rid in removed_ids:
        r = b_fam[rid]
        u = concept_rename_map.get(str(r.get("from", "")), str(r.get("from", "")))
        v = concept_rename_map.get(str(r.get("to", "")), str(r.get("to", "")))
        rem_by_pair[frozenset((u, v))].append(rid)
    for aid in added_ids:
        r = a_fam[aid]
        add_by_pair[frozenset((str(r.get("from", "")), str(r.get("to", ""))))].append(aid)

    paired_r: set[str] = set()
    paired_a: set[str] = set()
    for pkey in sorted(set(rem_by_pair) & set(add_by_pair), key=lambda s: sorted(s)):
        rlist, alist = rem_by_pair[pkey], add_by_pair[pkey]
        paired_r.update(rlist)
        paired_a.update(alist)
        if len(rlist) == 1 and len(alist) == 1:
            rr, ar = b_fam[rlist[0]], a_fam[alist[0]]
            rf = concept_rename_map.get(str(rr.get("from", "")), str(rr.get("from", "")))
            rt = concept_rename_map.get(str(rr.get("to", "")), str(rr.get("to", "")))
            af, at, rty, aty = str(ar.get("from", "")), str(ar.get("to", "")), str(rr.get("type", "")), str(ar.get("type", ""))
            rev = rf == at and rt == af and rf != rt
            if rev and rty == aty:
                kind, cat, det = "turned_round", "turned round", f"{rf} --{rty}--> {rt} => {af} --{aty}--> {at}"
            elif rev:
                kind, cat, det = "turned_round_and_retyped", "turned round & retyped", f"{rf} --{rty}--> {rt} => {af} --{aty}--> {at}"
            else:
                kind, cat, det = "retyped", "retyped", f"{af} {rty} -> {aty} {at}"
            categories[cat] += 1
            paired.append(PairedChange(kind, (rlist[0],), (alist[0],), det))
        elif len(rlist) == 1:
            rr = b_fam[rlist[0]]
            new_types = " + ".join(str(a_fam[aid].get("type", "")) for aid in alist)
            categories["split"] += 1
            paired.append(PairedChange("split", tuple(rlist), tuple(alist), f"{rr.get('from')} {rr.get('type')} {rr.get('to')} -> {new_types}"))
        elif len(alist) == 1:
            categories["merged"] += 1
            paired.append(PairedChange("merged", tuple(rlist), tuple(alist), f"{len(rlist)} edges -> {alist[0]}"))
        else:
            categories["reorganized"] += len(rlist)
            paired.append(PairedChange("reorganized", tuple(rlist), tuple(alist), f"{len(rlist)} -> {len(alist)} edges"))

    if len(added_ids) > len(paired_a):
        categories["new connections"] += len(added_ids) - len(paired_a)
    if len(removed_ids) > len(paired_r):
        categories["removed connections"] += len(removed_ids) - len(paired_r)
    for mid in modified_ids:
        p = f_patch[mid]
        if "status" in p:
            categories["status changed"] += 1
        if "context" in p:
            categories["reason updated"] += 1
        if "evidence" in p:
            pc, pdet = _count_evidence_page_corrections(p["evidence"])
            if pc:
                categories["page corrected"] += pc
                highlights.extend(f"{mid}: {d}" for d in pdet[:2])
            else:
                categories["evidence changed"] += 1
        for fk in p:
            field_changes[fk] += 1
    highlights.extend(f"{pc.kind.replace('_', ' ')}: {pc.detail}" for pc in paired[:3])


def _summarize_study_maps(
    before: RepoState, after: RepoState, f_patch: Mapping[str, JsonObject], modified_ids: list[str],
    paired: list[PairedChange], categories: Counter[str], field_changes: Counter[str], highlights: list[str],
) -> int:
    b_fam, a_fam = before.get("study_maps", {}), after.get("study_maps", {})
    b_smaps, a_smaps = before.get("module_source_maps", {}), after.get("module_source_maps", {})
    compacted = 0
    for smid in modified_ids:
        br, ar = b_fam[smid], a_fam[smid]
        mb, ub, ma, ua = str(br.get("module_id", "")), str(br.get("unit_id", "")), str(ar.get("module_id", "")), str(ar.get("unit_id", ""))
        is_comp = False
        if mb == ma and ub == ua and isinstance(bd := br.get("data"), dict) and isinstance(ad := ar.get("data"), dict):
            try:
                eb = expand_map(bd, b_smaps.get(mb, {}), mb, ub)
                ea = expand_map(ad, a_smaps.get(ma, {}), ma, ua)
                is_comp = values_equal(_coerce_json(eb), _coerce_json(ea))
            except MaterialReferenceError:
                is_comp = False
        if is_comp:
            compacted += 1
            categories["compacted (0 semantic changes)"] += 1
            continue
        p = f_patch[smid]
        _walk_changed_leaf_keys(p, field_changes)
        data_p = p.get("data")
        if isinstance(data_p, dict) and isinstance(st_p := data_p.get("stages"), dict) and diff_op(st_p) == "KeyedList":
            if isinstance(ob := st_p.get("@order_before"), list) and isinstance(oa := st_p.get("@order_after"), list):
                moved = _moved_keys_in_order([str(x) for x in ob], [str(x) for x in oa])
                if moved:
                    categories["stages moved"] += len(moved)
                    paired.extend(PairedChange("moved", (f"{smid}:{m}",), (f"{smid}:{m}",), f"stage {m} moved") for m in moved[:2])
            if isinstance(st_add := st_p.get("@added"), dict):
                categories["stages added"] += len(st_add)
            if isinstance(st_rem := st_p.get("@removed"), dict):
                categories["stages removed"] += len(st_rem)
            if isinstance(ch := st_p.get("@changed"), dict):
                for st_id, sp in ch.items():
                    sk: Counter[str] = Counter()
                    _walk_changed_leaf_keys(sp, sk)
                    if any(k.endswith(".locator") or k == "locator" for k in sk):
                        categories["page corrected"] += 1
                        highlights.append(f"{smid}/{st_id}: page/locator corrected")
                    else:
                        categories["stages edited"] += 1
    if compacted:
        highlights.append(f"{compacted} compacted to material_ref (0 semantic changes)")
    return compacted


def summarize_state_diff(
    before: RepoState,
    after: RepoState,
    state_patch: Mapping[str, Mapping[str, JsonObject]],
) -> ComparisonReport:
    """Build a Helix-style grouped-by-kind summary with GumTree pairing and compaction detection."""
    all_families = sorted(set(before) | set(after) | set(state_patch))
    priority: tuple[str, ...] = ("concepts", "relations", "units", "study_maps", "module_source_maps", "notes")
    ordered_families: list[str] = [f for f in priority if f in all_families]
    ordered_families.extend(f for f in all_families if f not in ordered_families)

    concept_rename_map: dict[str, str] = {}
    kinds: list[KindSummary] = []
    total_changes = compaction_only = accounted = 0

    for family in ordered_families:
        b_fam, a_fam, f_patch = before.get(family, {}), after.get(family, {}), state_patch.get(family, {})
        added_ids = sorted(rid for rid, p in f_patch.items() if diff_op(p) == "Insert")
        removed_ids = sorted(rid for rid, p in f_patch.items() if diff_op(p) == "Delete")
        modified_ids = sorted(rid for rid, p in f_patch.items() if diff_op(p) not in ("Insert", "Delete"))
        unchanged = len(set(b_fam) & set(a_fam)) - len(modified_ids)
        paired: list[PairedChange] = []
        categories: Counter[str] = Counter()
        field_changes: Counter[str] = Counter()
        highlights: list[str] = []

        if family == "concepts":
            _summarize_concepts(b_fam, a_fam, f_patch, added_ids, removed_ids, modified_ids, paired, categories, field_changes, highlights, concept_rename_map)
        elif family == "relations":
            _summarize_relations(b_fam, a_fam, f_patch, added_ids, removed_ids, modified_ids, paired, categories, field_changes, highlights, concept_rename_map)
        elif family == "units":
            nodes_changed = 0
            for uid in modified_ids:
                p = f_patch[uid]
                _walk_changed_leaf_keys(p, field_changes)
                if isinstance(dp := p.get("data"), dict):
                    if isinstance(km := dp.get("knowledge_map"), dict) and isinstance(np_p := km.get("nodes"), dict) and diff_op(np_p) == "KeyedList":
                        if isinstance(ch := np_p.get("@changed"), dict):
                            nodes_changed += len(ch)
                            for np_i in ch.values():
                                if isinstance(np_i, dict):
                                    categories["lecture points linked to topics" if "concept_ids" in np_i else "lecture points edited"] += 1
                        if isinstance(ob := np_p.get("@order_before"), list) and isinstance(oa := np_p.get("@order_after"), list):
                            moved = _moved_keys_in_order([str(x) for x in ob], [str(x) for x in oa])
                            if moved:
                                categories["lecture points moved"] += len(moved)
                        if isinstance(np_add := np_p.get("@added"), dict):
                            categories["lecture points added"] += len(np_add)
                        if isinstance(np_rem := np_p.get("@removed"), dict):
                            categories["lecture points removed"] += len(np_rem)
                    if "scope_sources" in dp or "source_selections" in dp:
                        categories["unit sources/pages updated"] += 1
            if nodes_changed:
                highlights.append(f"{nodes_changed} lecture points updated across {len(modified_ids)} units")
        elif family == "study_maps":
            compaction_only += _summarize_study_maps(before, after, f_patch, modified_ids, paired, categories, field_changes, highlights)
        elif family == "module_source_maps":
            for mid in modified_ids:
                lk: Counter[str] = Counter()
                _walk_changed_leaf_keys(f_patch[mid], lk)
                field_changes.update(lk)
                loc_cnt = sum(v for k, v in lk.items() if k.endswith(".locator"))
                if loc_cnt:
                    categories["page/locator corrected"] += loc_cnt
                    highlights.append(f"{mid}: page/locator corrected")
                else:
                    categories["routes updated"] += 1
        elif family == "notes":
            if removed_ids and added_ids:
                anchors_n = [
                    (rid, aid) for rid in removed_ids for aid in added_ids
                    if (isinstance(rm := b_fam[rid].get("meta"), dict) and rm.get("superseded_by") == aid)
                    or (isinstance(rb := b_fam[rid].get("body"), str) and len(rb) >= 40 and rb == a_fam[aid].get("body"))
                ]
                for rid, aid, sim in _mutual_best_pairs(
                    {rid: _note_features(b_fam[rid]) for rid in removed_ids},
                    {aid: _note_features(a_fam[aid]) for aid in added_ids},
                    min_dice=0.45, anchors=anchors_n,
                ):
                    paired.append(PairedChange("replaced", (rid,), (aid,), f"{rid} -> {aid}", sim))
                    categories["note replaced"] += 1
                    highlights.append(f"replaced {rid} -> {aid}")
            for nid in modified_ids:
                p = f_patch[nid]
                for fk in p:
                    field_changes[fk] += 1
                if isinstance(rp := p.get("relpath"), dict):
                    categories["note moved"] += 1
                    paired.append(PairedChange("moved", (nid,), (nid,), f"{rp.get('@before')} -> {rp.get('@after')}"))
                if isinstance(mp := p.get("meta"), dict):
                    categories["status/superseded updated" if ("superseded_by" in mp or "state" in mp) else ("note renamed" if "title" in mp else "metadata updated")] += 1
                if "body" in p:
                    cat = _classify_note_body(str(b_fam[nid].get("body", "")), str(a_fam[nid].get("body", "")))
                    categories[cat] += 1
                    if cat == "body replaced":
                        highlights.append(f"{nid}: body replaced")
        else:
            for rid in modified_ids:
                _walk_changed_leaf_keys(f_patch[rid], field_changes)
                categories["modified"] += 1

        rec_changes = len(added_ids) + len(removed_ids) + len(modified_ids)
        total_changes += rec_changes
        accounted += rec_changes
        kinds.append(KindSummary(
            kind=family, before_count=len(b_fam), after_count=len(a_fam),
            added=len(added_ids), removed=len(removed_ids), modified=len(modified_ids),
            unchanged=unchanged, equal=(rec_changes == 0), paired=tuple(paired),
            categories=dict(categories), field_changes=dict(field_changes),
            highlights=tuple(highlights[:4]), added_ids=tuple(added_ids),
            removed_ids=tuple(removed_ids), modified_ids=tuple(modified_ids),
        ))

    unnamed = max(0, sum(len(v) for v in state_patch.values()) - accounted)
    return ComparisonReport(
        equal=(total_changes == 0), kinds=tuple(kinds), total_changes=total_changes,
        semantic_changes=total_changes - compaction_only, compaction_only_changes=compaction_only,
        unnamed_changes=unnamed,
    )


def format_one_page_report(report: ComparisonReport, *, before_label: str = "before", after_label: str = "after") -> str:
    """Render a compact grouped-by-kind one-page summary."""
    if report.equal:
        return f"State comparison ({before_label} -> {after_label}): identical (0 changes)."
    lines = [
        f"State comparison: {before_label} -> {after_label}",
        f"Summary: {report.total_changes} record changes ({report.semantic_changes} semantic, {report.compaction_only_changes} compaction-only, {report.unnamed_changes} unnamed)",
        "",
    ]
    unchanged_parts: list[str] = []
    for k in report.kinds:
        if k.equal:
            if k.before_count > 0:
                unchanged_parts.append(f"{k.kind} ({k.before_count})")
            continue
        delta = f"{k.before_count}->{k.after_count}" if k.before_count != k.after_count else f"{k.after_count}"
        lines.append(f"- {k.kind} [{delta}]: +{k.added} added, -{k.removed} removed, ~{k.modified} modified")
        if k.categories:
            lines.append("    breakdown: " + ", ".join(f"{n}: {c}" for n, c in sorted(k.categories.items(), key=lambda x: (-x[1], x[0]))))
        for label, ids in (("added", k.added_ids), ("removed", k.removed_ids)):
            if ids and k.kind != "relations":
                extra = f" (+{len(ids) - 5} more)" if len(ids) > 5 else ""
                lines.append(f"    {label}: {', '.join(ids[:5])}{extra}")
        lines.extend(f"    e.g. {hl}" for hl in k.highlights[:3])
    if unchanged_parts:
        lines.extend(["", "Unchanged: " + ", ".join(unchanged_parts)])
    return "\n".join(lines)


def report_as_dict(report: ComparisonReport) -> JsonObject:
    return {
        "equal": report.equal,
        "total_changes": report.total_changes,
        "semantic_changes": report.semantic_changes,
        "compaction_only_changes": report.compaction_only_changes,
        "unnamed_changes": report.unnamed_changes,
        "kinds": [
            {
                "kind": k.kind, "before_count": k.before_count, "after_count": k.after_count,
                "added": k.added, "removed": k.removed, "modified": k.modified,
                "unchanged": k.unchanged, "equal": k.equal, "categories": dict(k.categories),
                "field_changes": dict(k.field_changes), "highlights": list(k.highlights),
                "paired": [
                    {"kind": p.kind, "before_ids": list(p.before_ids), "after_ids": list(p.after_ids), "detail": p.detail, "similarity": p.similarity}
                    for p in k.paired
                ],
                "added_ids": list(k.added_ids), "removed_ids": list(k.removed_ids), "modified_ids": list(k.modified_ids),
            }
            for k in report.kinds
        ],
    }

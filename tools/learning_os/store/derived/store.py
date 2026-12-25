"""Disposable content-addressed persistence for derived state.

Layout (all beneath generated/, never authoritative — deleting the whole
directory only costs recomputation):

    generated/derived-state/state-v1.json
    generated/derived-state/blobs/<sha256 hex of the canonical bytes>

Blobs are immutable values under content hashes; the state file maps
logical node IDs to the key they were built under plus their output hash.
Publication is blobs-first, state-last, each file via tmp + os.replace,
so a crash can orphan a blob but never leaves state pointing at a
half-written one. Path safety mirrors genout/outputs.py: no symlinks, no
``..``, everything stays beneath generated/.

Single-writer assumption: one process publishes at a time (generation and
search maintenance both run under the operator lock / single CLI process).
Concurrent publishers could interleave read-modify-write cycles on the
state file; the damage is bounded to lost cache entries (every entry is
still hash-verified on read), but it is not done deliberately.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from learning_os.domain.failures import TransactionFailure
from learning_os.store.derived.model import DerivedError, NodeState
from learning_os.store.fs import atomic_write_bytes_exclusive

#: Top-level generated/ directory owned by this store. genout/outputs.py
#: must keep it out of stale-file garbage collection (single source of
#: truth for that exemption lives here, next to the writer).
DERIVED_TOP_DIR = "derived-state"

STATE_FILENAME = "state-v1.json"
STATE_SCHEMA_VERSION = 1
BLOBS_DIRNAME = "blobs"

_BLOB_RE = re.compile(r"[0-9a-f]{64}")


def _state_payload(states: dict[str, NodeState]) -> dict:
    """State file content: the GEN-HEADER warning block plus node entries."""
    return {
        "_generated": {
            "warning": (
                "GENERATED file - do not edit; "
                "delete generated/derived-state/ to reset the cache"
            ),
            "generator": "learning_os.store.derived.store",
        },
        "schema_version": STATE_SCHEMA_VERSION,
        "nodes": {
            key: {"node_key": item.node_key, "output_sha256": item.output_sha256, "blob": item.blob}
            for key, item in states.items()
        },
    }


def derived_dir(root: Path) -> Path:
    """The derived-state directory (not created as a side effect)."""
    return root / "generated" / DERIVED_TOP_DIR


def state_path(root: Path) -> Path:
    """The state index path (not created as a side effect)."""
    return derived_dir(root) / STATE_FILENAME


def canonical_bytes(value: Any) -> bytes:
    """Deterministic serialization for hashing and blob storage.

    Same shape as the machine projections (sorted keys, compact
    separators, trailing newline). Not JSON-serializable input is a
    programming bug and raises.
    """
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise DerivedError(f"derived value is not deterministically serializable: {exc}") from exc
    return (text + "\n").encode("utf-8")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key: {key!r}")
        seen[key] = value
    return seen


def read_state(root: Path) -> dict[str, NodeState]:
    """Parse persisted node states; any corruption reads as empty.

    A missing, unreadable, unparseable, wrong-version, or wrongly shaped
    state file — including a blob reference that is not exactly
    ``blobs/<the entry's own output hash>`` — is an ordinary cache miss,
    never an error.
    """
    try:
        raw = state_path(root).read_bytes()
    except OSError:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicates)
    except (ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict) or data.get("schema_version") != STATE_SCHEMA_VERSION:
        return {}
    nodes = data.get("nodes")
    if not isinstance(nodes, dict):
        return {}
    states: dict[str, NodeState] = {}
    for node_id, entry in nodes.items():
        if not isinstance(node_id, str) or not node_id or not isinstance(entry, dict):
            continue
        key = entry.get("node_key")
        output = entry.get("output_sha256")
        blob = entry.get("blob")
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(output, str)
            or not _BLOB_RE.fullmatch(output)
            or blob != f"{BLOBS_DIRNAME}/{output}"
        ):
            continue
        states[node_id] = NodeState(node_key=key, output_sha256=output, blob=blob)
    return states


def invalidate(root: Path, node_id: str) -> None:
    """Drop one node's state entry; its blob is left as a harmless orphan.

    Self-healing for hash-verified but wrongly shaped values (tampering):
    the next evaluation misses and rebuilds from current inputs. Blobs are
    never deleted here — identical values share one blob across nodes.
    """
    states = read_state(root)
    if node_id not in states:
        return
    del states[node_id]
    _atomic_write(
        _checked_store_dir(root) / STATE_FILENAME,
        canonical_bytes(_state_payload(states)))


def lookup(root: Path, node_id: str, *,
           states: dict[str, NodeState] | None = None) -> tuple[NodeState, Any] | None:
    """Verified reuse: entry plus an existing blob with a matching hash.

    Anything else — missing entry, missing or symlinked blob, hash
    mismatch, unparseable blob — is a cache miss (None). The blob path is
    derived from the verified output hash, never trusted from the entry.
    ``states`` is a pre-read state index; callers evaluating many nodes
    pass one shared read instead of re-parsing the index per node.
    """
    if states is None:
        states = read_state(root)
    state = states.get(node_id)
    if state is None:
        return None
    blob_path = derived_dir(root) / BLOBS_DIRNAME / state.output_sha256
    try:
        if blob_path.is_symlink():
            return None
        data = blob_path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() != state.output_sha256:
        return None
    try:
        return state, json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None


def _checked_store_dir(root: Path, *, blobs: bool = False) -> Path:
    gen = root / "generated"
    if gen.is_symlink():
        raise TransactionFailure("generated output root may not be a symbolic link")
    gen.mkdir(parents=True, exist_ok=True)
    try:
        gen.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise TransactionFailure("generated output root escapes the repository") from exc
    state = derived_dir(root)
    blob_dir = state / BLOBS_DIRNAME
    required = (state, blob_dir) if blobs else (state,)
    for current in required:
        if current.is_symlink():
            raise TransactionFailure(f"derived-state path is a symbolic link: {current.name}")
        if current.exists() and not current.is_dir():
            raise TransactionFailure(f"derived-state parent is not a directory: {current.name}")
        current.mkdir(exist_ok=True)
    target = blob_dir if blobs else state
    try:
        target.resolve().relative_to(gen.resolve())
    except ValueError as exc:
        raise TransactionFailure("derived-state path escapes generated/") from exc
    return target


def _atomic_write(target: Path, content: bytes) -> None:
    if target.is_symlink():
        raise TransactionFailure(f"derived-state path is a symbolic link: {target.name}")
    atomic_write_bytes_exclusive(target, content, error_factory=TransactionFailure)


def write_derived_file(root: Path, name: str, content: bytes) -> None:
    """Replace one file beside the state index, under the same path rules."""
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise TransactionFailure(f"derived-state file name must be a plain filename: {name!r}")
    _atomic_write(_checked_store_dir(root) / Path(name).name, content)


def stage_node_blob(root: Path, node_id: str, *, node_key: str, value: Any) -> NodeState:
    """Write one node's blob without publishing its state entry.

    The blob-first half of `store_node`, for callers that publish many
    entries with one index write (`engine.evaluate_many`). The staged
    blob is an unreferenced orphan until `publish_staged_states` runs —
    safe under crash (collected later, never served) — and the entry
    reaches the index only through that call, never by hand.
    """
    if not node_id:
        raise DerivedError("derived node id must be nonempty")
    data = canonical_bytes(value)
    digest = hashlib.sha256(data).hexdigest()
    blobs = _checked_store_dir(root, blobs=True)
    _atomic_write(blobs / digest, data)
    return NodeState(node_key=node_key, output_sha256=digest, blob=f"{BLOBS_DIRNAME}/{digest}")


def publish_staged_states(root: Path, staged: dict[str, NodeState]) -> None:
    """Publish staged entries with one state-index read-modify-write.

    Merges into the CURRENT index (read here, not at staging time), so
    an entry another evaluation committed meanwhile survives; staged
    entries overwrite only their own node ids. Empty publishes nothing
    and creates nothing (all-hit evaluations stay read-only). Blobs
    must already be staged: the index never references missing bytes.
    """
    if not staged:
        return
    states = read_state(root)
    states.update(staged)
    _atomic_write(
        _checked_store_dir(root) / STATE_FILENAME,
        canonical_bytes(_state_payload(states)))


def store_node(root: Path, node_id: str, *, node_key: str, value: Any) -> NodeState:
    """Publish one node's value: blob first, state index last, atomically.

    Returns the persisted state. Overwrites any previous entry for the
    node. A corrupt existing state file is replaced, not merged.
    """
    state = stage_node_blob(root, node_id, node_key=node_key, value=value)
    publish_staged_states(root, {node_id: state})
    return state


def sweep_unreferenced_blobs(root: Path, *, dry_run: bool = False) -> dict[str, int]:
    """Delete blobs no current state entry references; return counts.

    Crash-safe by construction: the state index is read first and only
    files it does not name are removed, so a blob written but not yet
    published (a crash between blob and state) is at most deleted as an
    orphan, while every blob the surviving state references is kept.
    Call only after the state is durable, under the single-writer
    assumption (operator lock / single CLI process). Symlinks and
    non-blob names are left alone.
    """
    states = read_state(root)
    referenced = {state.output_sha256 for state in states.values()}
    blobs_dir = derived_dir(root) / BLOBS_DIRNAME
    try:
        entries = list(blobs_dir.iterdir())
    except OSError:
        return {"referenced": len(referenced), "kept": 0, "deleted": 0,
                "skipped": 0}
    kept = deleted = skipped = 0
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file():
                skipped += 1
                continue
        except OSError:
            skipped += 1
            continue
        if not _BLOB_RE.fullmatch(entry.name):
            skipped += 1
            continue
        if entry.name in referenced:
            kept += 1
            continue
        if dry_run:
            deleted += 1
            continue
        try:
            entry.unlink()
            deleted += 1
        except OSError:
            skipped += 1
    return {"referenced": len(referenced), "kept": kept, "deleted": deleted,
            "skipped": skipped}

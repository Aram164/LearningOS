"""Request-local material proofs and the synthesis observation port."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Protocol

from learning_os.store.contracts.write_scopes import WriteScopeError, guard_tool_output_path
from learning_os.store.layout import resolve_symlinks_inside
from learning_os.store.materials.resolution import (
    MaterialPathError,
    open_material_relpath,
    parse_material_relpath,
    resolve_route_material_files,
    route_checksum_from_files,
)
from learning_os.store.revisions import load_revisions, revision_ledger_path


class MaterialObservations(Protocol):
    def revision(self, artifact_id: str) -> int: ...
    def is_file(self, path: Path) -> bool: ...
    def read_bytes(self, path: Path) -> bytes: ...
    def observe_material(self, material: str, recorded_digest: str) -> dict: ...
    def route_checksum(self, repo, route: dict, cache: dict | None = None) -> str: ...


class ProofStrength(IntEnum):
    INDEX_MATCH = 1
    BYTE_DIGEST = 2


@dataclass(frozen=True)
class FileInstance:
    device: int
    inode: int
    mode: int
    size: int
    modified: int
    changed: int

    @classmethod
    def from_stat(cls, st: os.stat_result) -> FileInstance:
        return cls(st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class IndexedFile(Protocol):
    @property
    def size(self) -> int: ...
    @property
    def mtime_ns(self) -> int: ...
    @property
    def ctime_ns(self) -> int: ...
    @property
    def sha256(self) -> str: ...


@dataclass(frozen=True)
class FileObservation:
    root: Path
    relative: str
    physical: Path
    instance: FileInstance
    strength: ProofStrength
    sha256: str


# ---------------------------------------------------- verified material proof cache
#
# A copy/restore/move can change a material file's ctime while preserving its
# bytes, so the index row's metadata proof no longer matches and the normal
# path re-hashes the whole corpus on every search.  After a real byte hash
# proves a file instance, the digest is remembered under its exact stat
# identity (including dev/inode/ctime) in the owner-only derived area.  A later
# observation may reuse that proof only for exactly the same instance; any
# mutation, copy, tampered cache or permission problem forces a fresh byte
# hash.  The index's size/mtime/ctime check stays authoritative.
_PROOF_SCHEMA_VERSION = 1
_PROOF_FILENAME = "proofs-v1.json"
_PROOF_MAX_BYTES = 16 * 1024 * 1024


def _proof_store_dir(core_root: Path) -> Path:
    return core_root.resolve().parent / "reading-memory" / "derived" / "material-proofs"


def _proof_store_path(core_root: Path) -> Path:
    return _proof_store_dir(core_root) / _PROOF_FILENAME


def _proof_cache_enabled() -> bool:
    return os.environ.get("LOS_NO_CACHE") != "1"


def _owner_only_directory(path: Path) -> bool:
    try:
        status = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(status.st_mode)
        and not stat.S_ISLNK(status.st_mode)
        and status.st_uid == os.getuid()
        and stat.S_IMODE(status.st_mode) & 0o077 == 0
    )


def _instance_key(instance: FileInstance) -> list[int]:
    return [
        instance.device,
        instance.inode,
        instance.mode,
        instance.size,
        instance.modified,
        instance.changed,
    ]


def _entries_digest(entries: dict[str, dict[str, object]]) -> str:
    raw = json.dumps(
        entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _valid_proof_relative(relative: str) -> bool:
    path = Path(relative)
    return bool(relative) and not path.is_absolute() and ".." not in path.parts


def _validate_proof_entries(value: object) -> dict[str, dict[str, object]] | None:
    if not isinstance(value, dict) or len(value) > 100_000:
        return None
    entries: dict[str, dict[str, object]] = {}
    for relative, entry in value.items():
        if not isinstance(relative, str) or not _valid_proof_relative(relative):
            return None
        if not isinstance(entry, dict) or set(entry) != {"instance", "sha256"}:
            return None
        instance = entry.get("instance")
        sha = entry.get("sha256")
        if (
            not isinstance(instance, list)
            or len(instance) != 6
            or any(not isinstance(item, int) or isinstance(item, bool) for item in instance)
            or not isinstance(sha, str)
            or len(sha) != 64
            or any(ch not in "0123456789abcdef" for ch in sha)
        ):
            return None
        entries[relative] = entry
    return entries


def _read_proof_entries(core_root: Path) -> dict[str, dict[str, object]]:
    if not _proof_cache_enabled():
        return {}
    directory = _proof_store_dir(core_root)
    if not _owner_only_directory(directory):
        return {}
    try:
        path = guard_tool_output_path(_proof_store_path(core_root))
    except WriteScopeError:
        return {}
    try:
        status = os.lstat(path)
    except OSError:
        return {}
    if (
        not stat.S_ISREG(status.st_mode)
        or stat.S_ISLNK(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) & 0o077
        or status.st_nlink != 1
        or status.st_size > _PROOF_MAX_BYTES
    ):
        return {}
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}
    if (
        not isinstance(data, dict)
        or set(data) != {"schema_version", "entries", "entries_sha256"}
        or data.get("schema_version") != _PROOF_SCHEMA_VERSION
    ):
        return {}
    entries = _validate_proof_entries(data.get("entries"))
    if entries is None:
        return {}
    checksum = data.get("entries_sha256")
    if (
        not isinstance(checksum, str)
        or len(checksum) != 64
        or any(ch not in "0123456789abcdef" for ch in checksum)
        or checksum != _entries_digest(entries)
    ):
        return {}
    return entries


def _write_proof_entries(core_root: Path, entries: dict[str, dict[str, object]]) -> None:
    if not _proof_cache_enabled():
        return
    try:
        store_root = core_root.resolve().parent / "reading-memory"
        if not _owner_only_directory(store_root):
            return
        safe_derived = guard_tool_output_path(
            store_root / "derived", allow_existing_dir=True)
        safe_directory = guard_tool_output_path(
            safe_derived / "material-proofs", allow_existing_dir=True)
        for directory in (safe_derived, safe_directory):
            if directory.is_symlink():
                return
            if directory.exists():
                if not _owner_only_directory(directory):
                    return
            else:
                directory.mkdir(mode=0o700)
                if not _owner_only_directory(directory):
                    return
        path = guard_tool_output_path(safe_directory / _PROOF_FILENAME)
        if path.is_symlink():
            return
        payload = json.dumps(
            {
                "schema_version": _PROOF_SCHEMA_VERSION,
                "entries": entries,
                "entries_sha256": _entries_digest(entries),
            },
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        if len(payload) > _PROOF_MAX_BYTES:
            return
        fd, temporary_name = tempfile.mkstemp(dir=safe_directory, prefix=f".{_PROOF_FILENAME}.")
        temporary = guard_tool_output_path(temporary_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError, WriteScopeError):
        return


class LiveMaterialObservations:
    def __init__(self, root: Path, cache: dict | None = None):
        self._root = root.resolve()
        # The old argument remains accepted for existing callers and test fakes.
        # Index matches and byte digests never share that untyped mapping.
        self._paths: dict[tuple[Path, str], FileObservation | None] = {}
        self._negative: dict[tuple[Path, str], FileInstance | None] = {}
        self._byte_digests: dict[tuple[Path, FileInstance], str] = {}
        self._directories: dict[Path, FileInstance | None] = {}
        self._binding_paths: set[Path] = set()
        self._authored: dict[Path, FileInstance | None] = {}
        self._revisions: dict[str, int] | None = None
        self._changed = False
        self._proof_entries: dict[str, dict[str, object]] | None = None
        self._proof_dirty: dict[str, dict[str, object]] = {}
        self.byte_hashes = 0
        self.bytes_hashed = 0
        self.final_stat_calls = 0

    @property
    def materials_root(self) -> Path:
        return self._root.parent / "materials"

    def revision(self, artifact_id: str) -> int:
        if self._revisions is None:
            ledger = revision_ledger_path(self._root)
            before = self._instance(ledger)
            inputs = {ledger: before}
            if before is not None and stat.S_ISLNK(before.mode):
                target = ledger.resolve()
                if target.is_relative_to(self._root):
                    inputs[target] = self._instance(target)
            self._revisions = load_revisions(self._root)
            self._authored.update(inputs)
            self._changed |= any(self._instance(path) != expected for path, expected in inputs.items())
        return self._revisions.get(artifact_id, 0)

    def is_file(self, path: Path) -> bool:
        return path.is_file()

    def observe_retrieval_input(self, path: Path, *, discovery: bool = True) -> None:
        relative = path.relative_to(self._root).as_posix()
        page_domain = relative in {"knowledge", "curriculum"} or relative.startswith((
            "knowledge/concepts", "curriculum/modules", "sources",
        ))
        knowledge_domain = discovery and relative.startswith((
            "knowledge/notes", "knowledge/summaries", "knowledge/concept-relations",
            "system/schema", "system/contracts",
        ))
        if page_domain or knowledge_domain:
            if path not in self._authored:
                proof = self._instance(path)
                self._authored[path] = proof
                if proof is not None and stat.S_ISLNK(proof.mode):
                    try:
                        resolved = path.resolve(strict=True)
                        resolved.relative_to(self._root)
                    except (OSError, ValueError):
                        return
                    self._authored.setdefault(resolved, self._instance(resolved))

    def read_bytes(self, path: Path) -> bytes:
        before = self._instance(path)
        if path in self._authored and self._authored[path] != before:
            self._changed = True
        self._authored[path] = before
        data = path.read_bytes()
        if before is None or self._instance(path) != before:
            self._changed = True
            raise OSError("authored input changed while reading")
        return data

    @staticmethod
    def _instance(path: Path) -> FileInstance | None:
        try:
            return FileInstance.from_stat(path.lstat())
        except OSError:
            return None

    def observe_directory(self, path: Path) -> FileInstance | None:
        """Pin a directory entry, including a link, absent target or size check."""
        if path not in self._directories:
            self._directories[path] = self._instance(path)
        return self._directories[path]

    def observe_binding(self, path: Path) -> None:
        """Pin a resolved source/route entry and every physical parent."""
        root = self.materials_root
        relative = path.relative_to(root)
        current = root
        self._binding_paths.add(root)
        for part in relative.parts:
            parent = self.observe_directory(current)
            if parent is None or not stat.S_ISDIR(parent.mode):
                return
            current = current / part
            self._binding_paths.add(current)
        self.observe_directory(current)

    def binding_entries(self) -> dict[str, list[int] | None]:
        """Capture the material entries visited while building the public context."""
        root = self.materials_root
        return {
            path.relative_to(root).as_posix(): self._stamp(self._directories[path])
            for path in self._binding_paths
        }

    @staticmethod
    def _stamp(proof: FileInstance | None) -> list[int] | None:
        if proof is None:
            return None
        return [proof.device, proof.inode, proof.mode, proof.size, proof.modified, proof.changed]

    def renew_bindings(self, entries: object) -> bool:
        """Check cached entries parent-first. Never follow a cached path through a link."""
        if not isinstance(entries, dict) or "." not in entries:
            return False
        root = self.materials_root
        directories: set[Path] = set()
        # "." precedes even entries whose names start with punctuation.
        for name in sorted(entries, key=lambda key: (key != ".", key)):
            relative = Path(name)
            if (not name or "\x00" in name or relative.is_absolute() or ".." in relative.parts
                    or relative.as_posix() != name):
                return False
            path = root / relative
            if path != root and path.parent not in directories:
                return False
            proof = self.observe_directory(path)
            if self._stamp(proof) != entries[name]:
                return False
            if proof is not None and stat.S_ISDIR(proof.mode):
                directories.add(path)
        return root not in directories or ".flat" in entries

    def _checked_instance(self, root: Path, physical: Path) -> FileInstance:
        for directory in physical.parents:
            if directory == root:
                break
            proof = self.observe_directory(directory)
            if proof is None:
                raise MaterialPathError("missing", f"no directory at {directory}")
            if not stat.S_ISDIR(proof.mode):
                raise MaterialPathError("symlink", f"unsafe material directory {directory}")
        instance = self._instance(physical)
        if instance is None:
            raise MaterialPathError("missing", f"material is unavailable at {physical}")
        if not stat.S_ISREG(instance.mode):
            raise MaterialPathError("not-regular", f"material is not a regular file at {physical}")
        return instance

    def _proof_entries_for_request(self) -> dict[str, dict[str, object]]:
        if self._proof_entries is None:
            self._proof_entries = _read_proof_entries(self._root)
        return self._proof_entries

    def _cached_proof(self, relative: str, instance: FileInstance) -> str | None:
        if not _proof_cache_enabled():
            return None
        entry = self._proof_entries_for_request().get(relative)
        if entry is None or entry.get("instance") != _instance_key(instance):
            return None
        sha = entry.get("sha256")
        return sha if isinstance(sha, str) else None

    def _remember_proof(self, relative: str, instance: FileInstance, digest: str) -> None:
        if not _proof_cache_enabled() or not _valid_proof_relative(relative):
            return
        entry = {"instance": _instance_key(instance), "sha256": digest}
        if self._proof_entries_for_request().get(relative) == entry:
            return
        self._proof_entries_for_request()[relative] = entry
        self._proof_dirty[relative] = entry

    def _save_proofs(self) -> None:
        if not self._proof_dirty or not _proof_cache_enabled():
            return
        entries = _read_proof_entries(self._root)
        # Keep proofs from other requests when readable; a corrupted or missing
        # file starts clean, and this request's fresh hashes are still saved.
        if not entries and self._proof_entries:
            entries = dict(self._proof_entries)
        entries.update(self._proof_dirty)
        _write_proof_entries(self._root, entries)
        self._proof_dirty.clear()

    def observe_file(
        self, relative: str, *, minimum: ProofStrength = ProofStrength.BYTE_DIGEST,
        indexed: IndexedFile | None = None, materials_root: Path | None = None,
        pdf_only: bool = True,
    ) -> FileObservation:
        """Observe a boundary-checked path, escalating to bytes only when required."""
        logical_root = self.materials_root if materials_root is None else materials_root
        pure = parse_material_relpath(relative, pdf_only=pdf_only)
        root = logical_root.resolve()
        self.observe_directory(logical_root)
        self.observe_directory(root)
        physical = root.joinpath(*pure.parts)
        key = (root, relative)
        prior = self._paths.get(key)
        try:
            instance = self._checked_instance(root, physical)
        except MaterialPathError:
            self._changed |= prior is not None
            self._paths[key] = None
            self._negative[key] = self._instance(physical)
            raise
        if key in self._paths and (prior is None or prior.instance != instance):
            self._changed = True
        digest = self._byte_digests.get((root, instance))
        strength = ProofStrength.BYTE_DIGEST
        if digest is None:
            if minimum == ProofStrength.INDEX_MATCH and indexed is not None and (
                instance.size, instance.modified, instance.changed
            ) == (indexed.size, indexed.mtime_ns, indexed.ctime_ns):
                digest = indexed.sha256
                strength = ProofStrength.INDEX_MATCH
            else:
                cached = self._cached_proof(relative, instance)
                if cached is not None:
                    digest = cached
                    strength = ProofStrength.BYTE_DIGEST
                    self._byte_digests[(root, instance)] = digest
                else:
                    try:
                        digest = self._hash_file(logical_root, relative, physical, instance, pdf_only)
                    except MaterialPathError as exc:
                        self._changed |= exc.reason == "changed" or prior is not None
                        raise
                    except OSError as exc:
                        self._changed |= prior is not None
                        raise MaterialPathError("io-error", f"could not hash {relative}: {exc}") from exc
                    self._byte_digests[(root, instance)] = digest
                    self.byte_hashes += 1
                    self.bytes_hashed += instance.size
                    self._remember_proof(relative, instance, digest)
        if prior is not None and prior.sha256 != digest:
            self._changed = True
        observation = FileObservation(root, relative, physical, instance, strength, digest)
        self._paths[key] = observation
        return observation

    def _hash_file(
        self, root: Path, relative: str, physical: Path, instance: FileInstance, pdf_only: bool,
    ) -> str:
        opened, descriptor = open_material_relpath(root, relative, pdf_only=pdf_only)
        with os.fdopen(descriptor, "rb") as stream:
            if opened != physical or FileInstance.from_stat(os.fstat(stream.fileno())) != instance:
                raise MaterialPathError("changed", f"material changed during open: {relative}")
            hasher = hashlib.sha256()
            remaining = instance.size
            while remaining and (chunk := stream.read(min(remaining, 1 << 20))):
                hasher.update(chunk)
                remaining -= len(chunk)
            if (remaining or stream.read(1)
                    or FileInstance.from_stat(os.fstat(stream.fileno())) != instance
                    or self._instance(physical) != instance):
                raise MaterialPathError("changed", f"material changed while hashing: {relative}")
        return hasher.hexdigest()

    def validate(self) -> bool:
        """Renew consumed filesystem facts once, without rehashing their bytes."""
        if self._changed:
            return False
        # A source target may also be a checked file. Require agreement
        # between all observations and renew each physical entry only once.
        entries = self._directories.copy()
        for path, observed in self._authored.items():
            if entries.setdefault(path, observed) != observed:
                return False
        for (root, relative), proof in self._paths.items():
            observed = proof.instance if proof is not None else self._negative[(root, relative)]
            if entries.setdefault(root / relative, observed) != observed:
                return False
        for path, previous in entries.items():
            self.final_stat_calls += 1
            if self._instance(path) != previous:
                return False
        self._save_proofs()
        return True

    def observe_material(self, material: str, recorded_digest: str) -> dict:
        logical = Path(material)
        if not material or logical.is_absolute() or ".." in logical.parts:
            return {"status": "outside-boundary", "material": material}
        try:
            root = self.materials_root.resolve()
            target = resolve_symlinks_inside(root, root / logical, strict=False,
                                             observe_link=self.observe_directory)
            relative = target.relative_to(root).as_posix()
        except (OSError, ValueError):
            return {"status": "outside-boundary", "material": material}
        try:
            proof = self.observe_file(relative, pdf_only=False)
        except (MaterialPathError, OSError):
            return {"status": "missing", "material": material}
        return {
            "status": "current" if proof.sha256 == recorded_digest else "stale",
            "material": material, "live_digest": proof.sha256, "path": relative,
        }

    def route_files(self, repo, route: dict) -> dict[str, FileObservation]:
        root = repo.learningos_root / "materials"
        self.observe_directory(root)
        self.observe_directory(root / ".flat")
        output = {}
        for file in resolve_route_material_files(repo, route, observe_link=self.observe_directory):
            relative = file.path.relative_to(root).as_posix()
            try:
                output[file.material_uri] = self.observe_file(relative, materials_root=root, pdf_only=False)
            except MaterialPathError as exc:
                raise OSError(exc.message) from exc
        return output

    def route_checksum(self, repo, route: dict, cache: dict | None = None) -> str:
        return route_checksum_from_files(
            route, {uri: f"sha256:{proof.sha256}" for uri, proof in self.route_files(repo, route).items()},
        )

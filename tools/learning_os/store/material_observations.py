"""Request-local material proofs and the synthesis observation port."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Protocol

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


#: Bounded worker concurrency for coordinator-owned batch route BYTE_DIGEST hashing.
MAX_PROOF_HASH_WORKERS = 2
#: Minimum unique byte volume before spawning worker threads for route proofs.
MIN_PARALLEL_HASH_BYTES = 2 * 1024 * 1024


def _hash_file_detached(
    root: Path,
    relative: str,
    physical: Path,
    instance: FileInstance,
    pdf_only: bool,
) -> str:
    """Hash one pinned material file without reading or mutating observation state."""
    opened, descriptor = open_material_relpath(root, relative, pdf_only=pdf_only)
    with os.fdopen(descriptor, "rb") as stream:
        if opened != physical or FileInstance.from_stat(os.fstat(stream.fileno())) != instance:
            raise MaterialPathError("changed", f"material changed during open: {relative}")
        hasher = hashlib.sha256()
        remaining = instance.size
        while remaining and (chunk := stream.read(min(remaining, 1 << 20))):
            hasher.update(chunk)
            remaining -= len(chunk)
        if (
            remaining
            or stream.read(1)
            or FileInstance.from_stat(os.fstat(stream.fileno())) != instance
            or LiveMaterialObservations._instance(physical) != instance
        ):
            raise MaterialPathError("changed", f"material changed while hashing: {relative}")
    return hasher.hexdigest()


class LiveMaterialObservations:
    def __init__(self, root: Path, cache: dict | None = None):
        self._root = root.resolve()
        self._root_prefix = os.fspath(self._root).rstrip(os.sep) + os.sep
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
        raw = os.fspath(path)
        if raw.startswith(self._root_prefix):
            relative = raw[len(self._root_prefix):]
        else:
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

    def _checked_instance(
        self, root: Path, physical: Path, *, observe_dir=None
    ) -> FileInstance:
        observe = self.observe_directory if observe_dir is None else observe_dir
        for directory in physical.parents:
            if directory == root:
                break
            proof = observe(directory)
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
        if prior is not None and prior.sha256 != digest:
            self._changed = True
        observation = FileObservation(root, relative, physical, instance, strength, digest)
        self._paths[key] = observation
        return observation

    def _hash_file(
        self, root: Path, relative: str, physical: Path, instance: FileInstance, pdf_only: bool,
    ) -> str:
        return _hash_file_detached(root, relative, physical, instance, pdf_only)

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

    def _observe_route_batch(
        self,
        repo,
        routes: Sequence[dict],
        *,
        max_workers: int = MAX_PROOF_HASH_WORKERS,
        min_parallel_bytes: int | None = None,
    ) -> list[tuple[dict, dict[str, FileObservation]]]:
        """Resolve and BYTE_DIGEST-prove a batch of routes under one coordinator.

        All directory observations, path boundary validation, deduplication by
        ``(resolved_root, FileInstance)``, observation map updates, contradiction
        checks, negative observations, and error precedence stay strictly on the
        coordinator thread.  At most ``max_workers`` (default 2) worker threads
        run stateless ``_hash_file_detached`` over deduplicated pinned reads.

        Failure-equivalence boundary: Phase 1/1.5 perform read-only stat/hash
        reads across the caller's authorized route batch, while staging per-route
        and per-file directory observations so Phase 2 commits every observation
        map (``_directories``, ``_paths``, ``_negative``, ``_byte_digests``,
        ``_changed``, and counters) strictly in sequential route/file order.  If
        an earlier route or file fails, no later route or file mutates any
        observation state on ``self``.
        """
        logical_root = repo.learningos_root / "materials"
        self.observe_directory(logical_root)
        self.observe_directory(logical_root / ".flat")
        resolved_root = logical_root.resolve()
        self.observe_directory(resolved_root)

        staged_dirs: dict[Path, FileInstance | None] = {}

        def _make_dir_recorder(bucket: list[tuple[Path, FileInstance | None]]):
            def _record(path: Path) -> FileInstance | None:
                if path in self._directories:
                    return self._directories[path]
                if path not in staged_dirs:
                    staged_dirs[path] = self._instance(path)
                val = staged_dirs[path]
                bucket.append((path, val))
                return val

            return _record

        planned: list[
            tuple[
                dict,
                list[tuple[Path, FileInstance | None]],
                list[tuple[str, str, Path, FileInstance, list[tuple[Path, FileInstance | None]]]],
            ]
        ] = []
        partial_route_dirs: list[tuple[Path, FileInstance | None]] = []
        partial_tail: list[
            tuple[str, str, Path, FileInstance, list[tuple[Path, FileInstance | None]]]
        ] = []
        pre_dirs: list[tuple[Path, FileInstance | None]] = []
        unique_jobs: dict[tuple[Path, FileInstance], tuple[Path, str, Path, FileInstance]] = {}
        pre_error: tuple[str, tuple[Path, str] | None, Path | None, Exception] | None = None

        # Phase 1 (coordinator): resolve routes, validate boundaries, stat & deduplicate.
        for route in routes:
            route_dirs: list[tuple[Path, FileInstance | None]] = []
            try:
                resolved_files = resolve_route_material_files(
                    repo, route, observe_link=_make_dir_recorder(route_dirs)
                )
            except Exception as exc:
                partial_route_dirs = route_dirs
                pre_error = ("resolve", None, None, exc)
                break
            entries: list[
                tuple[str, str, Path, FileInstance, list[tuple[Path, FileInstance | None]]]
            ] = []
            route_failed = False
            for file in resolved_files:
                file_dirs: list[tuple[Path, FileInstance | None]] = []
                relative = file.path.relative_to(logical_root).as_posix()
                try:
                    pure = parse_material_relpath(relative, pdf_only=False)
                except MaterialPathError as exc:
                    pre_dirs = file_dirs
                    pre_error = ("parse", None, None, OSError(exc.message))
                    route_failed = True
                    break
                physical = resolved_root.joinpath(*pure.parts)
                try:
                    instance = self._checked_instance(
                        resolved_root, physical, observe_dir=_make_dir_recorder(file_dirs)
                    )
                except MaterialPathError as exc:
                    pre_dirs = file_dirs
                    pre_error = (
                        "checked",
                        (resolved_root, relative),
                        physical,
                        OSError(exc.message),
                    )
                    route_failed = True
                    break
                entries.append((file.material_uri, relative, physical, instance, file_dirs))
                digest_key = (resolved_root, instance)
                if digest_key not in self._byte_digests and digest_key not in unique_jobs:
                    unique_jobs[digest_key] = (logical_root, relative, physical, instance)
            if route_failed:
                # Preserve earlier files and staged dir observations of a failing
                # multifile route so Phase 2 replays them before raising pre_error.
                partial_route_dirs = route_dirs
                partial_tail = entries
                break
            planned.append((route, route_dirs, entries))

        # Execute unique BYTE_DIGEST reads (largest-first to minimize straggler tail).
        hashed: dict[tuple[Path, FileInstance], tuple[str | None, Exception | None]] = {}
        job_items = sorted(unique_jobs.items(), key=lambda kv: kv[0][1].size, reverse=True)
        total_bytes = sum(dk[1].size for dk, _ in job_items)
        unpatched_hasher = (
            getattr(self._hash_file, "__func__", None) is LiveMaterialObservations._hash_file
        )
        threshold_bytes = (
            MIN_PARALLEL_HASH_BYTES if min_parallel_bytes is None else min_parallel_bytes
        )
        use_parallel = (
            unpatched_hasher
            and max_workers > 1
            and len(job_items) >= 2
            and total_bytes >= threshold_bytes
        )
        if not use_parallel:
            for dk, (lroot, rel, phys, inst) in job_items:
                try:
                    hashed[dk] = (self._hash_file(lroot, rel, phys, inst, False), None)
                except Exception as exc:
                    hashed[dk] = (None, exc)
        else:
            def _run_detached(
                item: tuple[tuple[Path, FileInstance], tuple[Path, str, Path, FileInstance]],
            ) -> tuple[tuple[Path, FileInstance], str | None, Exception | None]:
                dk, (lroot, rel, phys, inst) = item
                try:
                    return dk, _hash_file_detached(lroot, rel, phys, inst, False), None
                except Exception as exc:
                    return dk, None, exc

            with ThreadPoolExecutor(
                max_workers=min(max_workers, len(job_items)),
                thread_name_prefix="los-proof-sha256",
            ) as pool:
                for dk, dig, err in pool.map(_run_detached, job_items):
                    hashed[dk] = (dig, err)

        # Phase 2 (coordinator): deterministic merge & error replay in exact route order.
        def _commit_dirs(dirs: list[tuple[Path, FileInstance | None]]) -> None:
            for dpath, dinst in dirs:
                if dpath not in self._directories:
                    self._directories[dpath] = dinst

        def _commit_entry(
            relative: str,
            physical: Path,
            instance: FileInstance,
            file_dirs: list[tuple[Path, FileInstance | None]],
        ) -> FileObservation:
            _commit_dirs(file_dirs)
            key = (resolved_root, relative)
            prior = self._paths.get(key)
            if key in self._paths and (prior is None or prior.instance != instance):
                self._changed = True
            digest_key = (resolved_root, instance)
            digest = self._byte_digests.get(digest_key)
            if digest is None:
                dig, err = hashed[digest_key]
                if err is not None:
                    if isinstance(err, MaterialPathError):
                        self._changed |= err.reason == "changed" or prior is not None
                        raise OSError(err.message) from err
                    self._changed |= prior is not None
                    raise OSError(f"could not hash {relative}: {err}") from err
                assert dig is not None
                digest = dig
                self._byte_digests[digest_key] = digest
                self.byte_hashes += 1
                self.bytes_hashed += instance.size
            if prior is not None and prior.sha256 != digest:
                self._changed = True
            observation = FileObservation(
                resolved_root, relative, physical, instance, ProofStrength.BYTE_DIGEST, digest
            )
            self._paths[key] = observation
            return observation

        results: list[tuple[dict, dict[str, FileObservation]]] = []
        for route, route_dirs, entries in planned:
            _commit_dirs(route_dirs)
            route_obs: dict[str, FileObservation] = {}
            for uri, relative, physical, instance, file_dirs in entries:
                route_obs[uri] = _commit_entry(relative, physical, instance, file_dirs)
            results.append((route, route_obs))

        if partial_route_dirs:
            _commit_dirs(partial_route_dirs)
        for _, relative, physical, instance, file_dirs in partial_tail:
            _commit_entry(relative, physical, instance, file_dirs)

        if pre_error is not None:
            _commit_dirs(pre_dirs)
            pre_kind, pre_key, pre_phys, pre_exc = pre_error
            if pre_kind == "checked" and pre_key is not None:
                prior_fail = self._paths.get(pre_key)
                self._changed |= prior_fail is not None
                self._paths[pre_key] = None
                self._negative[pre_key] = (
                    self._instance(pre_phys) if pre_phys is not None else None
                )
            raise pre_exc
        return results

    def route_files(self, repo, route: dict) -> dict[str, FileObservation]:
        _, obs_map = self._observe_route_batch(repo, (route,))[0]
        return obs_map

    def route_checksums(
        self,
        repo,
        routes: Sequence[dict],
        *,
        max_workers: int = MAX_PROOF_HASH_WORKERS,
    ) -> dict[str, str]:
        return {
            str(route["id"]): route_checksum_from_files(
                route,
                {uri: f"sha256:{proof.sha256}" for uri, proof in obs_map.items()},
            )
            for route, obs_map in self._observe_route_batch(repo, routes, max_workers=max_workers)
        }

    def route_checksum(self, repo, route: dict, cache: dict | None = None) -> str:
        return route_checksum_from_files(
            route, {uri: f"sha256:{proof.sha256}" for uri, proof in self.route_files(repo, route).items()},
        )

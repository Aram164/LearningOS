"""Read-only, allowlisted backup inventory and restore verification."""

from __future__ import annotations

import ast
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from learning_os.store import observations
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.contracts.manifest_contract import declared_version
from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    guard_tool_output_path,
    path_segment,
)
from learning_os.store.diary import DiaryError, DiaryStore
from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError, store_root
from learning_os.store.materials.research_store import (
    ANCHOR_SCHEMA,
    LIFECYCLE_SCHEMA,
    OBSERVATION_SCHEMA,
    RUNTIME_SCHEMA,
    ResearchStore,
    ResearchStoreError,
    verify_record_integrity,
)
from learning_os.store.private_journal import PrivateJournalError, parse_strict_json_object
from learning_os.store.study_store import StudyStore, StudyStoreError

#: The private reading store (ADR-021): a backup root only while it exists.
READING_MEMORY = "reading-memory"

#: Vault plugin state (P2a/P2b): inventoried under the Core authority because
#: the vault is the Core checkout. Restored semantically by the UI, never as
#: implicit authorization.
PLUGIN_STATE_PATH = ".obsidian/plugins/learningos-ui/data.json"
SENSITIVE_PLUGIN_STATE_KEYS = {
    "apikey", "token", "accesstoken", "refreshtoken", "authtoken", "bearertoken",
    "apitoken", "secret", "clientsecret", "apisecret", "password", "passphrase",
    "credential", "credentials", "authorization", "privatekey", "cookie",
}


def _plugin_state_coverage(manifest: dict[str, Any], restored_core: Path) -> dict[str, Any]:
    """Coverage verdict for vault plugin state (P2b / R07).

    Historical (pre-coverage) manifests stay verifiable and report their
    absence by name; a coverage-era manifest that claims presence must have
    the inventoried entry and the restored bytes (checksums already proved
    their content); presence claimed without an entry is a tampered manifest.
    An ``excluded-by-operator`` manifest proves the operator omitted plugin
    state explicitly and rejects a restored tree that still carries it.
    """
    row = next((row for row in manifest["entries"]
                if row["root"] == "core" and row["path"] == PLUGIN_STATE_PATH), None)
    declared = manifest.get("plugin_state")
    if not isinstance(declared, dict):
        return {"id": "plugin-state-coverage", "ok": row is None,
                "detail": {"state": "absent-pre-coverage", "path": PLUGIN_STATE_PATH}}
    present = declared.get("present") is True
    coverage = declared.get("coverage")
    if coverage == "excluded-by-operator":
        reason = declared.get("reason") or "operator-skipped"
        if present or row is not None:
            return {"id": "plugin-state-coverage", "ok": False,
                    "detail": {"state": "declaration-inventory-mismatch", "path": PLUGIN_STATE_PATH}}
        restored = restored_core / PLUGIN_STATE_PATH
        try:
            present_at_restore = _inspect_path(restored) is not None
        except BackupManifestError:
            present_at_restore = True
        if present_at_restore:
            return {"id": "plugin-state-coverage", "ok": False,
                    "detail": {
                        "state": "present-while-excluded",
                        "reason": reason,
                        "path": PLUGIN_STATE_PATH,
                        "declared": True,
                        "present_at_backup": False,
                        "present_at_restore": True,
                        "degraded": True,
                    }}
        return {"id": "plugin-state-coverage", "ok": True,
                "detail": {
                    "state": "excluded-by-operator",
                    "reason": reason,
                    "path": PLUGIN_STATE_PATH,
                    "declared": True,
                    "present_at_backup": False,
                    "present_at_restore": False,
                    "degraded": True,
                }}
    if present != (row is not None):
        return {"id": "plugin-state-coverage", "ok": False,
                "detail": {"state": "declaration-inventory-mismatch", "path": PLUGIN_STATE_PATH}}
    if row is not None:
        restored = restored_core / PLUGIN_STATE_PATH
        if not restored.is_file() or restored.is_symlink():
            return {"id": "plugin-state-coverage", "ok": False,
                    "detail": {"state": "missing-in-restore", "path": PLUGIN_STATE_PATH}}
        try:
            _check_plugin_state(restored, row["sha256"])
        except BackupManifestError as exc:
            return {"id": "plugin-state-coverage", "ok": False,
                    "detail": {"state": "unsafe-plugin-state", "error": str(exc)}}
        return {"id": "plugin-state-coverage", "ok": True,
                "detail": {"state": "present", "path": PLUGIN_STATE_PATH}}
    return {"id": "plugin-state-coverage", "ok": True,
            "detail": {"state": "absent-at-backup", "path": PLUGIN_STATE_PATH}}


def _plugin_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        normalized = "".join(char for char in key.lower() if char.isalnum())
        if normalized in SENSITIVE_PLUGIN_STATE_KEYS:
            raise CredentialBearingPluginStateError("plugin state carries a credential-bearing field")
        if key in result:
            raise ValueError("duplicate plugin-state field")
        result[key] = value
    return result


def _reject_plugin_json_constant(_value: str) -> Any:
    raise ValueError("non-JSON plugin-state constant")


def _read_regular_bytes_nofollow(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BackupManifestError("plugin state is unreadable or malformed") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BackupManifestError("plugin state is unreadable or malformed")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    except OSError as exc:
        raise BackupManifestError("plugin state is unreadable or malformed") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_plugin_state_bytes(raw: bytes) -> None:
    parse_options = {"object_pairs_hook": _plugin_json_object,
                     "parse_constant": _reject_plugin_json_constant}
    parsed = json.loads(raw.decode("utf-8"), **parse_options)
    if not isinstance(parsed, dict):
        raise ValueError("plugin state is not an object")
    pending = [parsed]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "envelope_json":
                    child = json.loads(child, **parse_options)
                    if not isinstance(child, dict):
                        raise ValueError("Gateway envelope is not an object")
                pending.append(child)
        elif isinstance(value, list):
            pending.extend(value)


def _check_plugin_state(path: Path, expected_digest: str) -> None:
    # Inspect the exact bytes covered by the inventory, including recovery's
    # serialized Gateway envelope. Draft prose is intentionally opaque text.
    try:
        raw = _read_regular_bytes_nofollow(path)
        if "sha256:" + hashlib.sha256(raw).hexdigest() != expected_digest:
            raise BackupManifestError("plugin state differs from its inventory digest")
        _validate_plugin_state_bytes(raw)
    except BackupManifestError:
        raise
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise BackupManifestError("plugin state is unreadable or malformed") from exc


def _classify_skipped_plugin_state(root: Path) -> str:
    """Classify an operator-skipped vault plugin state without leaking values or failing."""
    cursor = root
    for segment in PurePosixPath(PLUGIN_STATE_PATH).parts[:-1]:
        cursor = cursor / segment
        try:
            st = cursor.lstat()
        except FileNotFoundError:
            return "operator-skipped"
        except OSError:
            return "operator-skipped-malformed"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return "operator-skipped-malformed"
    target = cursor / PurePosixPath(PLUGIN_STATE_PATH).name
    try:
        st = target.lstat()
    except FileNotFoundError:
        return "operator-skipped"
    except OSError:
        return "operator-skipped-malformed"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "operator-skipped-malformed"
    try:
        raw = _read_regular_bytes_nofollow(target)
        _validate_plugin_state_bytes(raw)
    except CredentialBearingPluginStateError:
        return "operator-skipped-credential-bearing"
    except BackupManifestError:
        return "operator-skipped-malformed"
    except (OSError, ValueError, TypeError, RecursionError):
        return "operator-skipped-malformed"
    return "operator-skipped"


class BackupManifestError(ValueError):
    pass


class CredentialBearingPluginStateError(BackupManifestError):
    """Typed failure for plugin state carrying a sensitive credential-bearing field."""


def _stat_identity(path: Path) -> tuple[int, int, int, int, int]:
    """Filesystem identity proving a hashed file did not move afterwards.

    Size plus inode and both timestamps: an atomic same-size replacement
    changes the inode and ctime, an in-place rewrite changes mtime and
    ctime. Only a change that also preserves ctime (not settable through
    ordinary writes) could slip through; restore verification still hashes
    the bytes it receives, so this check bounds the inventory claim, not
    the restored bytes.
    """
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise BackupManifestError(f"backup path is not a regular file: {path}")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _inventory_file(label: str, rel: str, path: Path) -> tuple[dict[str, Any], tuple[int, int, int, int, int]]:
    """One inventoried file: identity proven before and after its one read.

    Capturing identity only after hashing pairs the old digest with the
    replacement's identity when the file is swapped in between, and the
    later verification then passes. Checking on both sides of the single
    content read closes that window for regular files and shipped UI
    assets alike.
    """
    try:
        before = _stat_identity(path)
    except OSError as exc:
        raise BackupManifestError(f"backup path is unreadable: {path}") from exc
    digest = _sha256_file(path)
    try:
        after = _stat_identity(path)
    except OSError as exc:
        raise _changed_during_inventory(label, f"{rel} became unreadable") from exc
    if after != before:
        raise _changed_during_inventory(label, f"{rel} changed")
    return {"root": label, "path": rel, "size": before[2], "sha256": digest}, before


def _changed_during_inventory(label: str, detail: str) -> BackupManifestError:
    return BackupManifestError(
        f"backup source changed during inventory ({label}: {detail}); "
        "retry the backup"
    )


def _sha256_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    digest = hashlib.sha256()
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise BackupManifestError(f"backup path is unreadable: {path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BackupManifestError(f"backup path is not a regular file: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        raise BackupManifestError(f"backup path is unreadable: {path}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    return "sha256:" + digest.hexdigest()


def _installer_declares_option(installer: Path, flag: str) -> bool:
    """Return True if the installer script declares ``flag`` in its CLI parser."""
    try:
        tree = ast.parse(installer.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "add_argument":
                if any(isinstance(arg, ast.Constant) and arg.value == flag for arg in node.args):
                    return True
    return False


def _refuse_unreadable(exc: OSError) -> None:
    """`os.walk` error callback: refuse the inventory rather than skip silently.

    Only admitted directories reach this. Excluded names are pruned before the
    walk descends into them, so anything that fails here is a tree the contract
    asked for and we could not read — which is a backup that would omit it.
    """
    raise BackupManifestError(
        f"backup path is unreadable: {exc.filename or '<unknown path>'}"
    ) from exc


def _safe_relative(value: str) -> PurePosixPath:
    if value == ".":
        return PurePosixPath(".")
    rel = PurePosixPath(value)
    if (
        not isinstance(value, str)
        or "\\" in value
        or rel.is_absolute()
        or not rel.parts
        or rel.as_posix() != value
        or any(part in {"", ".", ".."} for part in rel.parts)
    ):
        raise BackupManifestError(f"unsafe backup root declaration: {value}")
    return rel


def _inspect_path(path: Path) -> os.stat_result | None:
    """Distinguish genuine absence from failure to inspect an admitted path."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BackupManifestError(f"backup path is unreadable: {path}") from exc


def _load_contract(root: Path) -> dict[str, Any]:
    path = root / "system" / "contracts" / "backup-roots.yaml"
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BackupManifestError(f"cannot read backup root contract: {exc}") from exc
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int \
            or value.get("schema_version") != 1 \
            or value.get("contract") != "learningos-backup-roots":
        raise BackupManifestError("backup root contract has an unsupported shape")
    roots = value.get("roots")
    if not isinstance(roots, dict) or set(roots) != {"core", "ui", "materials", READING_MEMORY}:
        raise BackupManifestError(
            "backup root contract must declare core, ui, materials and reading-memory")
    for label, row in roots.items():
        if not isinstance(row, dict):
            raise BackupManifestError(f"backup root {label} must be an object")
        for field in ("trees", "files"):
            entries = row.get(field)
            if not isinstance(entries, list) or any(not isinstance(item, str) for item in entries):
                raise BackupManifestError(f"backup root {label}.{field} must be a string list")
            for item in entries:
                _safe_relative(item)
        if "exempt_derived" in row:
            exempt = row["exempt_derived"]
            if not isinstance(exempt, list) or any(not isinstance(item, str) for item in exempt):
                raise BackupManifestError(f"backup root {label}.exempt_derived must be a string list")
            for item in exempt:
                _safe_relative(item)
    return value


PLUGIN_ASSETS_TYPE = "learningos-ui-plugin-assets"
PLUGIN_ASSETS_KEYS = {"schema_version", "type", "shipped", "vault_owned"}


def _asset_names(values: Any, field: str) -> list[str]:
    """Mirror the UI installer's `_check_names` for either ownership list."""
    if not isinstance(values, list) or not values:
        if field == "shipped":
            raise BackupManifestError("plugin-assets.json declares no shipped assets")
        raise BackupManifestError(f"plugin-assets.json {field} must be a non-empty array")
    for name in values:
        if not isinstance(name, str) or not name.strip():
            raise BackupManifestError(f"plugin-assets.json {field} entries must be filenames")
        if "/" in name or "\\" in name or name in {".", ".."}:
            raise BackupManifestError(
                f"plugin-assets.json {field} entry {name!r} is not a bare filename"
            )
    if len(set(values)) != len(values):
        raise BackupManifestError(f"plugin-assets.json repeats a {field} asset")
    return values


def read_shipped_assets(ui_root: Path) -> list[str]:
    """The UI's own declaration of what it installs into a vault.

    Core cannot import the UI's installer to ask — they are separate
    repositories, and a restore root is only a directory on disk — so the shape
    `install.py` enforces is repeated here, deliberately and in one place. The
    bare-filename rule is not decoration: joining a `..` onto the plugin
    directory would walk a verification check out of the tree it is verifying.
    """
    path = ui_root / "plugin-assets.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupManifestError(f"plugin-assets.json could not be read: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BackupManifestError("plugin-assets.json is not an object")
    if set(parsed) != PLUGIN_ASSETS_KEYS:
        raise BackupManifestError(
            "plugin-assets.json must carry exactly " + ", ".join(sorted(PLUGIN_ASSETS_KEYS))
        )
    # bool is a subclass of int, so JSON `true` would otherwise pass as 1.
    if type(parsed.get("schema_version")) is not int or parsed["schema_version"] != 1:
        raise BackupManifestError("plugin-assets.json has an unsupported schema_version")
    if parsed.get("type") != PLUGIN_ASSETS_TYPE:
        raise BackupManifestError("plugin-assets.json has an unsupported type")
    shipped = _asset_names(parsed["shipped"], "shipped")
    vault_owned = _asset_names(parsed["vault_owned"], "vault_owned")
    overlap = sorted(set(shipped) & set(vault_owned))
    if overlap:
        raise BackupManifestError(
            f"plugin-assets.json: {', '.join(overlap)} cannot be both shipped and vault-owned"
        )
    return shipped


def _inside(authority: Path, relative: str) -> Path:
    rel = _safe_relative(relative)
    authority = authority.resolve()
    lexical = authority if relative == "." else authority.joinpath(*rel.parts)
    cursor = authority
    for part in (() if relative == "." else rel.parts):
        cursor = cursor / part
        if cursor.is_symlink():
            raise BackupManifestError(
                f"backup declaration traverses a symlink: {relative}"
            )
    try:
        resolved = lexical.resolve(strict=False)
        resolved.relative_to(authority)
    except (OSError, ValueError) as exc:
        raise BackupManifestError(f"backup declaration escapes {authority}: {relative}") from exc
    return lexical


def _admit_file(authority: Path, path: Path, excluded: set[str],
                scope: Path | None = None) -> bool:
    """A regular, non-linked file inside ``authority``, outside excluded names.

    ``scope`` is the declared tree being walked: excluded names prune what
    lies below a declaration, never the declared path itself, so an explicitly
    declared tree is admitted even when its own path includes an excluded name
    while every undeclared sibling stays out.
    """
    try:
        path.relative_to(authority)
        relative = path.relative_to(scope if scope is not None else authority)
    except ValueError:
        return False
    if any(part in excluded for part in relative.parts):
        return False
    st = _inspect_path(path)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    try:
        path.resolve().relative_to(authority.resolve())
    except OSError as exc:
        raise BackupManifestError(f"backup path is unreadable: {path}") from exc
    except ValueError:
        return False
    return True


def _materials_aliases(materials_root: Path, excluded: set[str]) -> dict[str, str]:
    """Record what `materials/.flat/` means, since no backup can contain it.

    Material URIs are id-shaped (`material://source-<id>/...`) and resolve
    through a farm of symlinks pointing at each source folder's physical spot in
    the subject taxonomy. Symlinks are never inventoried and `.flat` is excluded
    on purpose, so a restore has the folders and no way to address them (#31).

    The mapping cannot be recovered by guessing: a link name is not reliably its
    target's folder name — `source-scalable-dataframe-systems-paper` points at
    `data-systems/architecture/scalable-dataframe-systems`. It also cannot be
    read back from `build_materials_tree.py`, which is not in the backup at all.
    So it is captured here, as data, and rebuilt on restore from what was
    captured rather than from a rule about names.
    """
    flat = materials_root / ".flat"
    st = _inspect_path(flat)
    if st is None:
        return {}
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise BackupManifestError(f"materials alias path must be a directory: {flat}")
    aliases: dict[str, str] = {}
    try:
        entries = sorted(flat.iterdir())
    except OSError as exc:
        raise BackupManifestError(f"backup path is unreadable: {flat}") from exc
    for link in entries:
        if not link.is_symlink():
            continue
        try:
            target = link.resolve()
        except OSError as exc:
            raise BackupManifestError(f"backup path is unreadable: {link}") from exc
        if _inspect_path(target) is None:
            continue
        try:
            relative = target.relative_to(materials_root)
        except ValueError:
            continue  # an alias out of the materials tree is not ours to restore
        if not relative.parts or any(part in excluded for part in relative.parts):
            continue
        if not target.is_dir():
            continue
        aliases[link.name] = relative.as_posix()
    return aliases


def _git_provenance(root: Path) -> dict[str, Any]:
    """The commit this checkout was at, and whether it was clean.

    `None` is the answer whenever Git could not tell us — no repository, no
    `git`, a timeout, a locked index. `dirty` in particular is never guessed:
    reporting a checkout clean because `git status` failed would be the kind of
    confident wrong answer this inventory exists to avoid.
    """
    def _git(*args: str) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True, text=True, check=False, timeout=10,
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            )
        except (OSError, subprocess.SubprocessError):
            return None

    rev = _git("rev-parse", "HEAD")
    if rev is None or rev.returncode != 0:
        return {"commit": None, "dirty": None}
    commit = rev.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return {"commit": None, "dirty": None}

    status = _git("status", "--porcelain")
    if status is None or status.returncode != 0:
        return {"commit": commit, "dirty": None}
    return {"commit": commit, "dirty": bool(status.stdout.strip())}


def _declared_contract_version(root: Path) -> int | None:
    """The data format the tree under *root* declares, or None if it says nothing.

    Takes the root it is given rather than the module-level CONTRACT, which is
    bound to the running checkout — reading that for both sides of a comparison
    compares a file with itself and can never disagree.
    """
    from learning_os.store.contracts.data_contract import load_contract
    try:
        contract = load_contract(root / "system" / "contracts" / "data-contract.yaml")
    except (OSError, ValueError):
        return None
    declared = (contract or {}).get("contract_version")
    if isinstance(declared, int) and not isinstance(declared, bool):
        return declared
    return None


def _admitted_paths(authority: Path, declared: dict[str, Any],
                    excluded: set[str],
                    *,
                    skip_paths: set[str] | None = None) -> set[str]:
    """Every file the backup contract admits under one authority.

    Shared by the inventory and by restore verification, because the two must
    agree about what the backup is supposed to contain. Keeping a second copy
    of these rules for the verifier would be the `curriculum/thematic-groups`
    defect again — two lists that must match, discovered when they do not.
    """
    skipped = skip_paths or set()
    found: set[str] = set()
    for relative in declared["files"]:
        if _safe_relative(relative).as_posix() in skipped:
            continue
        path = _inside(authority, relative)
        if _admit_file(authority, path, excluded):
            rel = path.relative_to(authority).as_posix()
            if rel not in skipped:
                found.add(rel)
    for relative in declared["trees"]:
        # A declaration admits its own path even where a component is an
        # excluded name; the walk below still prunes excluded names, and
        # `_inside` still refuses a linked component.
        tree = _inside(authority, relative)
        tree_stat = _inspect_path(tree)
        if tree_stat is None or not stat.S_ISDIR(tree_stat.st_mode):
            continue
        for parent, dirs, files in os.walk(tree, onerror=_refuse_unreadable):
            dirs[:] = [name for name in dirs if name not in excluded]
            for name in dirs:
                subdir = Path(parent) / name
                if subdir.is_symlink():
                    # os.walk never descends into a link, so a symlinked
                    # subtree would leave the inventory without a trace —
                    # the failure _refuse_unreadable exists to prevent.
                    # Refuse, as a declared tree that is itself a symlink
                    # already does (_inside).
                    raise BackupManifestError(
                        f"declared backup tree contains a symlinked "
                        f"directory: {subdir}"
                    )
            for name in files:
                path = Path(parent) / name
                if _admit_file(authority, path, excluded, scope=tree):
                    found.add(path.relative_to(authority).as_posix())
    return found


def backup_authorities(
    root: Path,
    *,
    ui_root: Path | None = None,
    materials_root: Path | None = None,
) -> dict[str, Path]:
    """The resolved backup authorities for one Core checkout.

    Shared by the inventory and by the `--out` guard, because the two must
    agree about what "inside a backed-up root" means. Keeping a second copy
    of the sibling defaults for the guard would be two lists that must match.
    The private reading store is always named here, so no manifest can be
    written into it, but it is inventoried only while it exists.
    """
    root = root.resolve()
    return {
        "core": root,
        "ui": (ui_root or root.parent / "obsidian-ui").resolve(),
        "materials": (materials_root or root.parent / "materials").resolve(),
        READING_MEMORY: store_root(root),
    }


def _finish_interrupted_saves(root: Path, authority: Path) -> None:
    """Replay what a crash cut off, as the next save in each private store would.

    A journal that cannot be replayed stays where it is, and there is no backup.
    Research keeps its own command, ``los research-recover``.
    """
    reading = ReadingStore(root, root=authority)
    study = StudyStore(root, root=authority, is_private_authority_root=True)
    try:
        with reading.locked(create=False), reading.page_lock(create=False), study.locked():
            pass
    except (ReadingStoreError, StudyStoreError) as exc:
        raise BackupManifestError(
            f"BACKUP_PENDING_RECOVERY: an interrupted private save cannot be finished: {exc}"
        ) from exc


def build_backup_manifest(
    root: Path,
    *,
    ui_root: Path | None = None,
    materials_root: Path | None = None,
    now: dt.datetime | None = None,
    skip_plugin_state: bool = False,
) -> dict[str, Any]:
    authorities = backup_authorities(
        root, ui_root=ui_root, materials_root=materials_root)
    root = authorities["core"]
    ui_root = authorities["ui"]
    materials_root = authorities["materials"]
    contract = _load_contract(root)
    omitted = undeclared_operational_writes(root)
    if omitted:
        raise BackupManifestError("backup omits durable operational writes: " + ", ".join(omitted))
    excluded = set(contract.get("excluded_names") or [])
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    verified_aliases: dict[str, str] = {}
    # Every inventoried file across all roots, for the final cross-root
    # recheck: per-authority verification cannot see an earlier root's
    # file replaced while a later root is still being hashed.
    recorded_identities: list[tuple[str, Path, str, tuple[int, int, int, int, int]]] = []
    if _inspect_path(authorities[READING_MEMORY]) is None:
        # No reading has been recorded yet: an absent store is not a root of
        # this backup, and a restore that later holds one reports it unaccounted.
        authorities = {label: path for label, path in authorities.items()
                       if label != READING_MEMORY}
    elif authorities[READING_MEMORY].is_symlink():
        raise BackupManifestError(
            f"backup authority is a symlink: {READING_MEMORY}: {authorities[READING_MEMORY]}")
    for label, authority in authorities.items():
        if not authority.is_dir():
            raise BackupManifestError(f"backup authority is unavailable: {label}: {authority}")
        declared = contract["roots"][label]
        # `rglob` suppressed the errors raised while descending, so an
        # unreadable directory yielded nothing and raised nothing — the same
        # answer as an empty one, and its contents left the inventory without a
        # trace (#25). The shared walk uses `os.walk` and reports those, and
        # prunes excluded directory names before descending, so a tree the
        # contract deliberately skips is never read, never fails, and is never
        # confused with one that could not be read.
        observed_stats: dict[str, tuple[int, int, int, int, int]] = {}
        shipped_before: list[str] | None = None
        aliases_before: dict[str, str] | None = None
        if label == READING_MEMORY:
            _finish_interrupted_saves(root, authority)
        try:
            reading_store = (
                ReadingStore(root, root=authority)
                if label == READING_MEMORY
                else None
            )
            with (
                reading_store.locked(create=False, shared=True, recover=False)
                if reading_store is not None
                else contextlib.nullcontext(True)
            ) as reading_present, (
                reading_store.page_lock(create=False, shared=True, recover=False)
                if reading_store is not None
                else contextlib.nullcontext()
            ):
                if reading_store is not None and reading_present and reading_store.has_pending_journal():
                    raise BackupManifestError(
                        "BACKUP_PENDING_RECOVERY: reading-memory holds uncommitted "
                        "journal entries; recover ReadingStore before creating a backup"
                    )
                if reading_store is not None and reading_present and reading_store.has_pending_page_journal():
                    raise BackupManifestError(
                        "BACKUP_PENDING_RECOVERY: reading-memory/pages holds uncommitted "
                        "journal entries; recover the page store before creating a backup"
                    )
                research_store = (
                    ResearchStore(root, root=authority, is_private_authority_root=True)
                    if label == READING_MEMORY
                    else None
                )
                study_store = (
                    StudyStore(root, root=authority, is_private_authority_root=True)
                    if label == READING_MEMORY
                    else None
                )
                diary_store = (
                    DiaryStore(root, root=authority, is_private_authority_root=True)
                    if label == READING_MEMORY
                    else None
                )
                with (
                    research_store.locked(create=False, shared=True, recover=False)
                    if research_store is not None
                    else contextlib.nullcontext(False)
                ) as research_present, (
                    study_store.locked(create=False, shared=True, recover=False)
                    if study_store is not None
                    else contextlib.nullcontext(False)
                ) as study_present, (
                    diary_store.locked(create=False, shared=True)
                    if diary_store is not None
                    else contextlib.nullcontext(False)
                ):
                    if research_store is not None and research_present and research_store.has_pending_journal():
                        raise BackupManifestError(
                            "BACKUP_PENDING_RECOVERY: reading-memory/research holds uncommitted "
                            "journal entries; run `los research-recover` before creating a backup"
                        )
                    if study_store is not None and study_present and study_store.has_pending_journal():
                        raise BackupManifestError(
                            "BACKUP_PENDING_RECOVERY: reading-memory/study holds uncommitted "
                            "journal entries; recover StudyStore before creating a backup"
                        )
                    if diary_store is not None:
                        diary_store.verify_for_backup()
                    core_skip = {PLUGIN_STATE_PATH} if (skip_plugin_state and label == "core") else None
                    admitted_before = _admitted_paths(
                        authority, declared, excluded, skip_paths=core_skip)
                    if label == "ui":
                        shipped_before = read_shipped_assets(authority)
                    if label == "materials":
                        aliases_before = _materials_aliases(authority, excluded)
                    for rel in sorted(admitted_before):
                        entry, identity = _inventory_file(label, rel, authority / rel)
                        entries[(label, rel)] = entry
                        observed_stats[rel] = identity
                    if label == "ui":
                        for name in shipped_before or []:
                            path = _inside(authority, f"plugin/{name}")
                            if not _admit_file(authority, path, excluded):
                                raise BackupManifestError(
                                    f"declared plugin asset cannot be backed up: plugin/{name}"
                                )
                            rel = path.relative_to(authority).as_posix()
                            entry, identity = _inventory_file(label, rel, path)
                            entries[(label, rel)] = entry
                            observed_stats[rel] = identity
                    # Stable-source check: the Core operator lock cannot
                    # serialize external writers, so prove the inventoried
                    # set and every hashed file's identity still hold before
                    # any success result can be built from these digests.
                    if _admitted_paths(
                        authority, declared, excluded, skip_paths=core_skip
                    ) != admitted_before:
                        raise _changed_during_inventory(label, "file set changed")
                    if label == "ui" and read_shipped_assets(authority) != shipped_before:
                        raise _changed_during_inventory(label, "plugin assets changed")
                    if label == "materials":
                        aliases_after = _materials_aliases(authority, excluded)
                        if aliases_after != aliases_before:
                            raise _changed_during_inventory(label, "materials aliases changed")
                        verified_aliases = aliases_after
                    for rel, identity in observed_stats.items():
                        try:
                            current = _stat_identity(authority / rel)
                        except OSError as exc:
                            raise _changed_during_inventory(
                                label, f"{rel} became unreadable") from exc
                        if current != identity:
                            raise _changed_during_inventory(label, f"{rel} changed")
                        recorded_identities.append((label, authority, rel, identity))
        except (ReadingStoreError, ResearchStoreError, StudyStoreError, DiaryError) as exc:
            raise BackupManifestError(
                f"reading store lock failed during backup manifest: {exc}"
            ) from exc
    # Cross-root recheck: accept the inventory only if every recorded
    # identity — from the first root hashed to the last — still holds,
    # so the manifest never combines states that did not coexist. This
    # reuses the recorded identities and hashes no bytes again.
    for label, authority, rel, identity in recorded_identities:
        try:
            current = _stat_identity(authority / rel)
        except OSError as exc:
            raise _changed_during_inventory(
                label, f"{rel} became unreadable") from exc
        if current != identity:
            raise _changed_during_inventory(label, f"{rel} changed")
    plugin_row = entries.get(("core", PLUGIN_STATE_PATH))
    if skip_plugin_state:
        plugin_state_meta: dict[str, Any] = {
            "path": PLUGIN_STATE_PATH,
            "declared": True,
            "present": False,
            "coverage": "excluded-by-operator",
            "reason": _classify_skipped_plugin_state(root),
        }
    else:
        if plugin_row is not None:
            _check_plugin_state(root / PLUGIN_STATE_PATH, plugin_row["sha256"])
        plugin_state_meta = {
            "path": PLUGIN_STATE_PATH,
            "declared": True,
            "present": ("core", PLUGIN_STATE_PATH) in entries,
        }
    rows = [entries[key] for key in sorted(entries)]
    aggregate = "sha256:" + hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    timestamp = (now or observations.now()).astimezone(dt.UTC).replace(microsecond=0)
    manifest = {
        "schema_version": 1,
        "type": "backup-manifest",
        "generated_at": timestamp.isoformat(),
        "roots": sorted(authorities),
        "entries": rows,
        "materials_aliases": verified_aliases,
        "plugin_state": plugin_state_meta,
        "provenance": {
            "core": _git_provenance(root),
            "ui": _git_provenance(ui_root),
            "data_contract_version": _declared_contract_version(root),
        },
        "aggregate_sha256": aggregate,
    }
    try:
        validate_contract(root, "backup-manifest.schema.json", manifest)
    except ValueError as exc:
        raise BackupManifestError(str(exc)) from exc
    return manifest


def undeclared_operational_writes(root: Path) -> list[str]:
    """Declared durable write scopes must be restorable even before first use.

    The capability catalogue is the write authority. Observing loader reads
    misses handler-owned state such as goal decisions, and walking existing
    files misses a new destination that has not been written yet.
    """
    contract = _load_contract(root)
    declared = contract["roots"]["core"]
    trees = [_safe_relative(value).as_posix() for value in declared["trees"]]
    files = set(declared["files"])
    catalogue = yaml.safe_load(
        (root / "system/contracts/capabilities.yaml").read_text(encoding="utf-8"))
    missing: set[str] = set()
    for family in ("commands", "internal_commands", "domain_capabilities"):
        for definition in catalogue.get(family, {}).values():
            for scope in definition.get("writes", []):
                if not scope.startswith("operations/"):
                    continue
                prefix = scope.split("*", 1)[0].rstrip("/")
                # A glob must be wholly covered by a declared tree. An exact
                # destination can additionally be covered by a declared file.
                if "*" not in scope and prefix in files:
                    continue
                if not any(prefix == tree or prefix.startswith(tree + "/") for tree in trees):
                    missing.add(scope)
    return sorted(missing)


def undeclared_canonical_inputs(root: Path) -> list[str]:
    """Canonical files the loader reads that the backup contract does not cover.

    The contract is an allowlist a person maintains, and #30 was an entry that
    person never added: `curriculum/thematic-groups.yaml` is read on every load
    and named in no declaration, so a backup completed while dropping it and
    said nothing. Keeping a second list of canonical inputs here to compare
    against would be that same defect one file further out — two lists that must
    agree, which is what already failed.

    So this observes the reads instead of describing them. `loading/yamlio.py`
    states it is the one place every domain loader gets its bytes, and it takes
    them from `read_text_inside`; recording that call during a load is the whole
    instrument. A path this reports is a file the system could not be rebuilt
    without and a backup would not contain.
    """
    from learning_os.store.loader import load_repo
    from learning_os.store.loading import yamlio

    root = root.resolve()
    contract = _load_contract(root)
    declared = contract["roots"]["core"]
    trees = [_safe_relative(value).as_posix() for value in declared["trees"]]
    files = {_safe_relative(value).as_posix() for value in declared["files"]}
    excluded = set(contract.get("excluded_names") or [])

    seen: set[str] = set()
    original = yamlio.read_text_inside

    def record(inside: Path, path: Path, **kwargs: Any) -> str:
        try:
            seen.add(Path(path).resolve().relative_to(root).as_posix())
        except (OSError, ValueError):
            pass  # a read outside the repository is not this contract's business
        return original(inside, path, **kwargs)

    yamlio.read_text_inside = record
    try:
        load_repo(root)
    finally:
        yamlio.read_text_inside = original

    undeclared = undeclared_operational_writes(root)
    for relative in sorted(seen):
        if any(part in excluded for part in PurePosixPath(relative).parts):
            continue
        if relative in files:
            continue
        if any(relative == tree or relative.startswith(tree + "/") for tree in trees):
            continue
        undeclared.append(relative)
    return sorted(set(undeclared))


_PRIVATE_STORE_CONTAINERS = frozenset({"pages", "research", "study"})
_PRIVATE_INFRA_NAMES = frozenset({".lock", ".journal", ".quarantine", ".DS_Store"})


def undeclared_private_subtrees(
    root: Path, *, authority_root: Path | None = None,
) -> list[str]:
    """Private store subtrees neither backed up nor explicitly exempt as derived (REQ-BKP-01).

    Checks both the declared code-level private store subtrees (ReadingStore,
    page store, ResearchStore, StudyStore, DiaryStore) and any live subtrees
    present under ``reading-memory/`` (ignoring lock/journal infrastructure).
    """
    from learning_os.store.materials.research_store import ALLOWED_SUBTREES as RESEARCH_SUBTREES
    from learning_os.store.study_store import ALLOWED_SUBTREES as STUDY_SUBTREES

    contract = _load_contract(root)
    declared = contract["roots"][READING_MEMORY]
    trees = [_safe_relative(value).as_posix() for value in declared["trees"]]
    files = {_safe_relative(value).as_posix() for value in declared["files"]}
    exempt = [_safe_relative(value).as_posix() for value in (declared.get("exempt_derived") or ())]
    covered = [*trees, *exempt]

    def _is_covered(rel: str) -> bool:
        if rel in files:
            return True
        return any(rel == item or rel.startswith(item + "/") for item in covered)

    candidates: set[str] = {
        "cards", "pending", "settled", "sessions", "log",
        "pages/records",
        *(f"research/{sub}" for sub in RESEARCH_SUBTREES),
        *(f"study/{sub}" for sub in STUDY_SUBTREES),
        "diary",
        "sealed-requests",
    }

    authority = authority_root.resolve() if authority_root is not None else store_root(root)
    if authority.is_dir() and not authority.is_symlink():
        for child in sorted(authority.iterdir()):
            if child.name in _PRIVATE_INFRA_NAMES or child.name.startswith(".tmp-"):
                continue
            if child.name in _PRIVATE_STORE_CONTAINERS and child.is_dir() and not child.is_symlink():
                for sub in sorted(child.iterdir()):
                    if sub.name in _PRIVATE_INFRA_NAMES or sub.name.startswith(".tmp-"):
                        continue
                    candidates.add(f"{child.name}/{sub.name}")
            else:
                candidates.add(child.name)

    return sorted(rel for rel in candidates if not _is_covered(rel))


def verify_backup_manifest(
    root: Path,
    manifest: dict[str, Any],
    *,
    restored_core: Path,
    restored_ui: Path,
    restored_materials: Path,
) -> dict[str, Any]:
    """Check a restore against its manifest; the reading store sits beside the restored Core."""
    try:
        validate_contract(root, "backup-manifest.schema.json", manifest)
    except ValueError as exc:
        raise BackupManifestError(str(exc)) from exc
    authorities = {
        "core": restored_core.resolve(),
        "ui": restored_ui.resolve(),
        "materials": restored_materials.resolve(),
        READING_MEMORY: store_root(restored_core),
    }
    issues = []
    rows = list(manifest["entries"])
    identities = [(row["root"], row["path"]) for row in rows]
    if len(identities) != len(set(identities)):
        issues.append({"root": "manifest", "path": "<entries>",
                       "issue": "duplicate-entry"})
    expected_aggregate = "sha256:" + hashlib.sha256(
        json.dumps(
            rows,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if manifest["aggregate_sha256"] != expected_aggregate:
        issues.append({"root": "manifest", "path": "<aggregate>",
                       "issue": "aggregate-mismatch"})
    for row in rows:
        if row["root"] not in authorities:
            issues.append({"root": row["root"], "path": row["path"],
                           "issue": "unknown-root"})
            continue
        authority = authorities[row["root"]]
        path = _inside(authority, row["path"])
        if not path.is_file() or path.is_symlink():
            issues.append({"root": row["root"], "path": row["path"], "issue": "missing"})
        elif path.stat().st_size != row["size"] or _sha256_file(path) != row["sha256"]:
            issues.append({"root": row["root"], "path": row["path"], "issue": "checksum-mismatch"})
    # Walking only the manifest answers "is everything we saved still here",
    # never "is anything here that we did not save". A canonical file the backup
    # never contained — left by an earlier partial restore, or planted — passed
    # verification untouched and was then loaded as real curriculum: a synthetic
    # restore with one extra note reported ok, and `load_repo` read 119 notes
    # where the backup held 118. `install.py` and `check-install-current.mjs`
    # already refuse an entry their manifest does not account for; a restore is
    # where that matters most. Named, never removed — an unexplained file may be
    # the only copy of something.
    contract = _load_contract(root)
    excluded = set(contract.get("excluded_names") or [])
    for label, authority in authorities.items():
        declared = contract["roots"].get(label)
        if declared is None or not authority.is_dir():
            continue
        listed = {row["path"] for row in rows if row["root"] == label}
        for relative in sorted(_admitted_paths(authority, declared, excluded) - listed):
            issues.append({"root": label, "path": relative, "issue": "unaccounted"})
    rm_authority = authorities[READING_MEMORY]
    if (rm_authority / "research").is_dir():
        for row in rows:
            if row["root"] != READING_MEMORY or not row["path"].startswith("research/"):
                continue
            rpath = _inside(rm_authority, row["path"])
            if not rpath.is_file() or rpath.is_symlink():
                continue
            rel = row["path"]
            try:
                raw = rpath.read_bytes()
                if rel.endswith(".jsonl"):
                    schema = LIFECYCLE_SCHEMA if rel.startswith("research/lifecycle/") else RUNTIME_SCHEMA
                    for line in raw.decode("utf-8").splitlines():
                        if line.strip():
                            validate_contract(root, schema, parse_strict_json_object(line.encode("utf-8")), label=rel)
                else:
                    kind: Literal["anchor", "observation"] | None = None
                    if rel.startswith("research/anchors/"):
                        schema, kind = ANCHOR_SCHEMA, "anchor"
                    elif rel.startswith("research/observations/"):
                        schema, kind = OBSERVATION_SCHEMA, "observation"
                    else:
                        schema = RUNTIME_SCHEMA
                    record = parse_strict_json_object(raw)
                    validate_contract(root, schema, record, label=rel)
                    if kind is not None:
                        # Restored immutable records must also carry their own
                        # identity and digest, under the filename of that identity.
                        verify_record_integrity(record, kind=kind)
                        if record.get(f"{kind}_id") != rpath.stem:
                            raise ValueError(f"{rel} holds another record's identity")
            except (OSError, UnicodeDecodeError, ValueError, PrivateJournalError, ResearchStoreError):
                issues.append({"root": READING_MEMORY, "path": rel, "issue": "research-record-invalid"})
    plugin_declared = manifest.get("plugin_state")
    if isinstance(plugin_declared, dict) and plugin_declared.get("coverage") == "excluded-by-operator":
        if ("core", PLUGIN_STATE_PATH) in set(identities):
            issues.append({"root": "core", "path": PLUGIN_STATE_PATH,
                           "issue": "excluded-plugin-state-listed"})
        try:
            excluded_restored = _inspect_path(restored_core / PLUGIN_STATE_PATH)
        except BackupManifestError:
            excluded_restored = None
        if excluded_restored is not None and (
            stat.S_ISLNK(excluded_restored.st_mode) or not stat.S_ISREG(excluded_restored.st_mode)
        ):
            issues.append({"root": "core", "path": PLUGIN_STATE_PATH,
                           "issue": "excluded-plugin-state-present"})
    return {"ok": not issues, "checked": len(manifest["entries"]), "issues": issues}


def _overlaps(left: Path, right: Path) -> bool:
    left = left.resolve()
    right = right.resolve()
    return left == right or left in right.parents or right in left.parents


def _rebuild_materials_alias_layer(
    manifest: dict[str, Any], restored_materials: Path, restored_core: Path
) -> dict[str, Any]:
    """Recreate `materials/.flat/` in the restore from the recorded mapping.

    Derived state a backup cannot carry is not missing canonical data. Without
    this every `material://` reference in an intact restore failed to resolve
    and the report said the canonical data was gone (#31) — the one answer an
    operator cannot afford to be given wrongly.

    A recorded alias whose folder is not in the restore is the other case, and
    stays a failure: that is a material actually lost.
    """
    aliases: dict[str, str] = manifest.get("materials_aliases") or {}
    detail: dict[str, Any] = {"recorded": len(aliases) if isinstance(aliases, dict) else 0}
    try:
        if not isinstance(aliases, dict):
            raise BackupManifestError("materials_aliases must be a mapping")
        flat_st = _inspect_path(restored_materials / ".flat")
        if flat_st is not None and (stat.S_ISLNK(flat_st.st_mode) or not stat.S_ISDIR(flat_st.st_mode)):
            raise BackupManifestError("materials alias directory must be a real directory")
        for name, relative in aliases.items():
            if not isinstance(name, str) or name in {"", ".", ".."} or any(
                    char in name for char in ("/", "\\", "\0")):
                raise BackupManifestError("materials alias name must be one safe path segment")
            if not isinstance(relative, str):
                raise BackupManifestError("materials alias target must be a relative path")
            _inside(restored_materials, relative)
    except (BackupManifestError, OSError, ValueError) as exc:
        detail["error"] = str(exc)
        return {"id": "materials-alias-layer", "ok": False, "detail": detail}

    # `Repo.materials_root` resolves material:// URIs at <core>/../materials, so
    # a restore laid out any other way validates against a tree this never
    # touches. Saying "rebuilt" about a layer the validation cannot see is the
    # same kind of confident wrong answer #31 is about.
    validated = (restored_core.parent / "materials").resolve()
    if aliases and restored_materials.resolve() != validated:
        detail["error"] = (
            f"restored materials must be at {validated} for material:// URIs to "
            f"resolve; got {restored_materials.resolve()}"
        )
        return {"id": "materials-alias-layer", "ok": False, "detail": detail}
    if not aliases:
        detail["note"] = (
            "no alias layer recorded in this manifest; id-shaped material:// URIs "
            "cannot resolve against the restore"
        )
        return {"id": "materials-alias-layer", "ok": True, "detail": detail}

    flat = restored_materials / ".flat"
    rebuilt: list[str] = []
    absent: list[str] = []
    try:
        flat.mkdir(parents=True, exist_ok=True)
        for name, relative in sorted(aliases.items()):
            target = restored_materials / relative
            if not target.is_dir() or target.is_symlink():
                absent.append(relative)
                continue
            link = flat / path_segment(name)
            if link.is_symlink() or link.exists():
                link.unlink()          # verification must be repeatable
            link.symlink_to(Path("..") / relative, target_is_directory=True)
            rebuilt.append(name)
    except OSError as exc:
        detail.update(rebuilt=len(rebuilt), error=str(exc))
        return {"id": "materials-alias-layer", "ok": False, "detail": detail}

    detail.update(rebuilt=len(rebuilt), absent_from_restore=sorted(absent)[:20],
                  absent_count=len(absent))
    return {"id": "materials-alias-layer", "ok": not absent, "detail": detail}


def _restore_provenance(manifest: dict[str, Any], restored_core: Path, root: Path) -> dict[str, Any]:
    recorded = manifest.get("provenance") or {}
    restored = _declared_contract_version(restored_core)
    running = _declared_contract_version(root)

    scope = "Core is restored as data only (rebuilding requires a Core checkout at recorded commit); UI is restored in full"

    check: dict[str, Any] = {
        "id": "restore-provenance",
        "ok": True,
        "detail": {
            "recorded": recorded,
            "restored_version": restored,
            "running_version": running,
            "scope": scope,
        }
    }

    if restored is None:
        check["ok"] = False
        check["detail"]["error"] = "restored tree declares no data format; pairing cannot be established"
        return check

    if recorded and recorded.get("data_contract_version") is not None:
        rec_ver = recorded["data_contract_version"]
        if rec_ver != restored:
            check["ok"] = False
            check["detail"]["error"] = f"manifest recorded data_contract_version {rec_ver} but restored data declares {restored}"
            return check

    if running is not None and restored != running:
        check["ok"] = False
        check["detail"]["error"] = f"restored data was written in format {restored} but verifying code declares {running}; a migration under tools/migrations/ may be required"
        return check

    if not recorded:
        check["detail"]["note"] = "manifest predates provenance capture; commit pairing is unverifiable"

    return check


def verify_restored_system(
    root: Path,
    manifest: dict[str, Any],
    *,
    restored_core: Path,
    restored_ui: Path,
    restored_materials: Path,
) -> dict[str, Any]:
    """Verify hashes, projections, validation, and a trusted restored UI bundle.

    This operates only on a separate restore tree.  It intentionally does not
    install the UI into a live vault or open Obsidian; those remain explicit
    post-restore approval steps. It executes the inventoried installer in
    dry-run mode: hashes prove integrity, not the trustworthiness of its code.
    """
    live_roots = (root.resolve(), (root.parent / "obsidian-ui").resolve(),
                  (root.parent / "materials").resolve())
    restored_roots = (
        restored_core.resolve(), restored_ui.resolve(), restored_materials.resolve(),
    )
    if READING_MEMORY in manifest.get("roots", []):
        live_roots += (store_root(root),)
        restored_roots += (store_root(restored_core),)
    if any(_overlaps(restored, live) for restored in restored_roots for live in live_roots):
        raise BackupManifestError(
            "restore verification requires three new directories outside every live root"
        )
    if any(
        _overlaps(left, right)
        for index, left in enumerate(restored_roots)
        for right in restored_roots[index + 1:]
    ):
        raise BackupManifestError("restored Core, UI, and materials roots must be disjoint")

    checksum = verify_backup_manifest(
        root,
        manifest,
        restored_core=restored_core,
        restored_ui=restored_ui,
        restored_materials=restored_materials,
    )
    checks: list[dict[str, Any]] = [{
        "id": "checksums",
        "ok": checksum["ok"],
        "detail": checksum,
    }]
    if not checksum["ok"]:
        return {"ok": False, "checks": checks, "manual_ui_open_required": True}

    checks.append(_restore_provenance(manifest, restored_core, root))
    checks.append(_plugin_state_coverage(manifest, restored_core))

    # Before loading: the alias layer is what makes material:// URIs resolvable,
    # and rebuilding it is not a loading concern — so its own failures are
    # reported as its own check rather than as "Core restore could not be loaded".
    try:
        alias_root = guard_tool_output_path(restored_materials, allow_existing_dir=True)
    except WriteScopeError as exc:
        checks.append({"id": "materials-alias-layer", "ok": False, "detail": {"error": str(exc)}})
    else:
        checks.append(_rebuild_materials_alias_layer(manifest, alias_root, restored_core))

    try:
        from learning_os.derive.projection import generate_all, write_outputs
        from learning_os.derive.validation import validate
        from learning_os.store.loader import load_repo

        repo = load_repo(restored_core)
        errors = [str(issue) for issue in validate(repo, online=False) if issue.severity == "E"]
        checks.append({"id": "canonical-validation", "ok": not errors,
                       "detail": {"errors": errors[:20]}})
        if not errors:
            outputs = generate_all(repo)
            write_outputs(repo, outputs)
            projected = json.loads(outputs["manifest.json"])
            checks.append({"id": "projection-regeneration", "ok": True,
                           "detail": {"snapshot_id": projected["_generated"]["snapshot_id"]}})
        else:
            projected = None
            checks.append({"id": "projection-regeneration", "ok": False,
                           "detail": {"reason": "canonical validation failed"}})
    except Exception as exc:
        projected = None
        checks.append({"id": "canonical-validation", "ok": False,
                       "detail": {"error": str(exc)}})
        checks.append({"id": "projection-regeneration", "ok": False,
                       "detail": {"reason": "Core restore could not be loaded"}})

    try:
        version = declared_version(restored_core)
        lock_path = restored_ui / "contracts" / f"manifest-v{version}.lock.json"
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        generated = (projected or {}).get("_generated") or {}
        contract_ok = (
            lock.get("contract_version") == generated.get("contract_version")
            and lock.get("schema_sha256") == generated.get("schema_sha256")
            and lock.get("closure_sha256") == generated.get("closure_sha256")
        )
        checks.append({"id": "ui-contract-lock", "ok": contract_ok, "detail": {
            "ui_version": lock.get("contract_version"),
            "core_version": generated.get("contract_version"),
            "ui_schema_sha256": lock.get("schema_sha256"),
            "core_schema_sha256": generated.get("schema_sha256"),
            "ui_closure_sha256": lock.get("closure_sha256"),
            "core_closure_sha256": generated.get("closure_sha256"),
        }})
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        checks.append({"id": "ui-contract-lock", "ok": False,
                       "detail": {"error": str(exc)}})

    # Two questions, two answers. "The declaration or an asset it requires is
    # missing" and "the bundle does not parse" are different recoveries, and a
    # restore that reported the first as the second sent you to rebuild
    # something that was never broken.
    try:
        shipped = read_shipped_assets(restored_ui)
    except BackupManifestError as exc:
        checks.append({"id": "ui-asset-declaration", "ok": False,
                       "detail": {"error": str(exc)}})
    else:
        missing = [
            name for name in shipped
            if not (restored_ui / "plugin" / name).is_file()
            or (restored_ui / "plugin" / name).is_symlink()
        ]
        checks.append({"id": "ui-asset-declaration", "ok": not missing,
                       "detail": {"shipped": shipped, "missing": missing}})

    # The restored install.py owns preflight_plugin_directory and all other
    # install inputs, including bases/*.base. Ask that exact installer, rather
    # than maintaining a second prerequisite list in Core. --local-build names
    # a restored local UI checkout (not a hosted --accepted-artifact bundle), and
    # --skip-tests avoids rebuilding a recovered bundle (and needing npm/network);
    # the existing bundle/contract checks below and above remain independent. A
    # disposable fresh vault proves source readiness, not compatibility with a live vault.
    installer = restored_ui / "install.py"
    installer_row = next((row for row in manifest["entries"]
                          if (row["root"], row["path"]) == ("ui", "install.py")), None)
    detail: dict[str, Any] = {
        "requirement": "restored install.py --local-build --dry-run --skip-tests",
        "scope": "installation inputs for a fresh vault; excludes UI runtime tests and live-vault checks",
    }
    if installer_row is None or not installer.is_file() or installer.is_symlink():
        detail["error"] = "restored install.py must be an inventoried regular file"
        preflight_ok = False
    else:
        detail["installer_sha256"] = installer_row["sha256"]
        try:
            resolved_installer = installer.resolve()
            # Pre-D-29 backed-up installers did not accept --local-build; detect via AST option
            # declaration rather than matching argparse stderr prose (PLAN D3).
            args = (["--local-build"] if _installer_declares_option(resolved_installer, "--local-build") else []) + [
                "--dry-run", "--skip-tests", "--vault",
            ]
            with tempfile.TemporaryDirectory(prefix="learningos-install-preflight-") as vault:
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(resolved_installer), *args, vault],
                    cwd=restored_ui, capture_output=True, text=True, timeout=30, check=False,
                )
                untouched = not any(Path(vault).iterdir())
                preflight_ok = result.returncode == 0 and untouched
                detail.update(returncode=result.returncode, stdout=result.stdout.strip()[-4000:],
                              stderr=result.stderr.strip()[-4000:], vault_unchanged=untouched)
        except (OSError, subprocess.SubprocessError) as exc:
            preflight_ok = False
            detail["error"] = str(exc)
    checks.append({"id": "ui-install-preflight", "ok": preflight_ok, "detail": detail})

    bundle = restored_ui / "plugin" / "main.js"
    if not bundle.is_file() or bundle.is_symlink():
        checks.append({"id": "ui-bundle-smoke", "ok": False,
                       "detail": {"reason": "restored plugin bundle is incomplete"}})
    else:
        try:
            result = subprocess.run(
                ["node", "--check", str(bundle)],
                cwd=restored_ui,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            checks.append({"id": "ui-bundle-smoke", "ok": result.returncode == 0,
                           "detail": {"stderr": result.stderr.strip()[:1000]}})
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append({"id": "ui-bundle-smoke", "ok": False,
                           "detail": {"error": str(exc)}})

    return {
        "ok": all(bool(check["ok"]) for check in checks),
        "checks": checks,
        "manual_ui_open_required": True,
    }

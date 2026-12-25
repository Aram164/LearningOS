"""Producer-owned version gate for canonical record schemas."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import yaml

from learning_os.store import observations
from learning_os.store.contracts.write_scopes import scoped_write_target
from learning_os.store.fs import atomic_write_text_exclusive, clean_git_env
from learning_os.store.loading.yamlio import safe_load

ROOT = Path(__file__).resolve().parents[4]
CONTRACT = ROOT / "system" / "contracts" / "data-contract.yaml"
SCHEMA_DIR = ROOT / "system" / "schema"

_HEADER = """\
# The repository's data-format contract.
#
# `contract_version` is the format canonical records are written in. The
# fingerprint is a sha256 over the schemas in system/schema/ that govern data at
# rest. A schema is left out only when it declares `x-governs: artifact` —
# something a command produces, like a health report or a backup inventory,
# where an edit redefines no record already written. Anything else counts,
# including a schema that declares nothing, so forgetting to classify one costs
# a needless bump rather than a hole in the gate (capability payload schemas
# stay excluded by living in a subdirectory).
#
# `make check` fails when the schemas change and this file does not, so a schema
# edit cannot silently redefine what "valid" means for data already on disk.
# When that fires, the fix is a decision, not a rubber stamp:
#
#   1. does existing data still validate?  tests/fixtures/formats/ answers this
#   2. if not, write the migration under tools/migrations/
#   3. python tools/schema_contract.py --bump --note "…" [--migration …]
#   4. freeze the new shape as tests/fixtures/formats/v<N>/
#
# Rebuild with: python tools/schema_contract.py --bump
"""


def record_schemas(schema_dir: Path = SCHEMA_DIR) -> list[Path]:
    """The schemas that govern data at rest, which is what the fingerprint covers.

    Reads each file rather than globbing them because the answer is declared
    inside the schema. Only an explicit `x-governs: artifact` is excluded; a
    schema that is unclassified, oddly classified, or unreadable counts as a
    record. That direction is deliberate — it costs an unnecessary bump, where
    the other direction would quietly drop a stored format out of the gate.
    This never raises: it runs inside `make check` and the pre-commit hook, and
    `tests/test_format_fixtures.py` is what makes an unclassified schema loud.
    """
    records = []
    for path in sorted(schema_dir.glob("*.schema.json")):
        try:
            declared = json.loads(path.read_text(encoding="utf-8")).get("x-governs")
        except (OSError, ValueError, AttributeError):
            declared = None
        if declared != "artifact":
            records.append(path)
    return records


def fingerprint(schema_dir: Path = SCHEMA_DIR) -> str:
    digest = hashlib.sha256()
    for path in record_schemas(schema_dir):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def load_contract(path: Path = CONTRACT) -> dict | None:
    if not path.exists():
        return None
    return safe_load(path.read_text(encoding="utf-8"))


def _write_contract(data: dict, root: Path, path: Path) -> None:
    target = scoped_write_target(
        root, path.absolute(), ("system/contracts/data-contract.yaml",),
    )
    atomic_write_text_exclusive(
        target,
        _HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        error_factory=OSError,
    )


def _int_version(value: object, *, label: str = "contract_version") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer, got {value!r}")
    return value


def check(schema_dir: Path = SCHEMA_DIR, path: Path = CONTRACT) -> tuple[bool, str]:
    contract = load_contract(path)
    if contract is None:
        return False, (
            f"no {path.name} — declare the current format with "
            "`.venv/bin/python tools/schema_contract.py --bump --note 'baseline'`"
        )
    try:
        version = _int_version(contract.get("contract_version"), label="contract_version")
    except ValueError as exc:
        return False, f"{path.name}: {exc}"
    recorded = contract.get("schema_fingerprint")
    current = fingerprint(schema_dir)
    if recorded == current:
        return True, (
            f"contract v{version} matches "
            f"{len(record_schemas(schema_dir))} record schemas"
        )
    return False, (
        f"record schemas changed but the data contract still declares "
        f"v{version}.\n"
        f"  recorded: {recorded}\n"
        f"  current:  {current}\n"
        "A schema edit redefines what 'valid' means for data already on disk.\n"
        "Confirm tests/fixtures/formats/ still loads, write a migration under\n"
        "tools/migrations/ if it does not, then run:\n"
        "  .venv/bin/python tools/schema_contract.py --bump --note \"<what changed>\""
    )


def _newest_frozen_fixture(repo_root: Path, version: int) -> str:
    """Return the highest `tests/fixtures/formats/v<N>/` that exists on disk."""
    formats = repo_root / "tests" / "fixtures" / "formats"
    frozen = sorted(
        (int(p.name.removeprefix("v")) for p in formats.glob("v[0-9]*") if p.is_dir()),
        reverse=True,
    )
    return f"tests/fixtures/formats/v{frozen[0] if frozen else version}/"


def _require_known_migration(migration: str | None, repo_root: Path) -> None:
    # K-3: the history entry is documentary — nothing executes it — but a
    # typo'd path silently records a migration that never existed. New bumps
    # must name a real file under tools/migrations/ (the README procedure).
    # Historical entries may dangle after a completed migration is removed,
    # so this runs only at write time, never at load.
    if migration is None:
        return
    candidate = (repo_root / migration).resolve()
    try:
        inside = candidate.is_relative_to(repo_root.resolve())
    except (OSError, ValueError):
        inside = False
    if not inside or not candidate.is_file():
        raise ValueError(
            f"unknown migration {migration!r}: expected a file under tools/migrations/"
        )


def bump(
    note: str,
    migration: str | None = None,
    schema_dir: Path = SCHEMA_DIR,
    path: Path = CONTRACT,
) -> dict:
    contract = load_contract(path) or {"contract_version": 0, "history": []}
    _require_known_migration(migration, path.parent.parent.parent)
    version = _int_version(contract.get("contract_version", 0), label="contract_version") + 1
    entry = {
        "version": version,
        "adopted": observations.today().isoformat(),
        "note": note,
        "migration": migration,
        # Point at the newest shape that is actually frozen, not at the one this
        # bump hopes will be. The freeze is step 4 of the README procedure and
        # has not happened yet at bump time, so writing `v{version}/` here
        # records a directory that does not exist — v13 carried exactly that
        # claim for three days and no test could see it. When a new fixture is
        # frozen, update this entry to name it;
        # `test_every_recorded_fixture_pointer_resolves` enforces the rest.
        "fixture": _newest_frozen_fixture(path.parent.parent.parent, version),
    }
    updated = {
        "contract_version": version,
        "schema_fingerprint": fingerprint(schema_dir),
        "record_schemas": len(record_schemas(schema_dir)),
        "history": list(contract.get("history") or []) + [entry],
    }
    _write_contract(updated, schema_dir.resolve().parents[1], path)
    return updated


def base_contract_version(base: str, path: Path = CONTRACT) -> int | None:
    """The contract version at git ref `base`, or None when unreadable.

    Fail closed: a base that does not resolve, or a checkout whose contract
    cannot be read there, is "unknown", never "zero".
    """
    repo_root = path.parent.parent.parent
    git_env = clean_git_env(extra={
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_GLOBAL": os.environ.get("GIT_CONFIG_GLOBAL", os.devnull),
        "GIT_CONFIG_NOSYSTEM": os.environ.get("GIT_CONFIG_NOSYSTEM", "1"),
    })
    resolved = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet",
         f"{base}^{{commit}}"],
        capture_output=True, text=True, timeout=30, env=git_env)
    if resolved.returncode != 0:
        return None
    shown = subprocess.run(
        ["git", "-C", str(repo_root), "show",
         f"{base}:{path.relative_to(repo_root)}"],
        capture_output=True, text=True, timeout=30, env=git_env)
    if shown.returncode != 0:
        return None
    loaded = safe_load(shown.stdout) or {}
    version = loaded.get("contract_version") if isinstance(loaded, dict) else None
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        return None
    return version


def rebump(
    note: str,
    migration: str | None = None,
    schema_dir: Path = SCHEMA_DIR,
    path: Path = CONTRACT,
    base: str = "origin/main",
) -> dict:
    """Fold a schema iteration into this branch's own top entry, in place.

    A branch may raise ``contract_version`` by at most one over its base
    (``tests/test_arch_ratchets.py`` checks it against ``LOS_RATCHET_BASE``).
    v57-v61 were five bumps in one evening for one issue, each moving the
    fixture snapshot and forcing a re-record. When a reviewed schema
    iteration lands after this branch already bumped, this rewrites that
    same entry — same version, new fingerprint and note — instead of
    appending a version nobody else ever adopted. It refuses to touch an
    entry at or below the base's version: that entry is the base's own
    adopted history, not this branch's to rewrite.
    """
    contract = load_contract(path)
    if not contract or not contract.get("history"):
        raise ValueError("no history entry to re-fingerprint; use --bump")
    current_version = _int_version(
        contract.get("contract_version"), label="contract_version",
    )
    at_base = base_contract_version(base, path)
    top_version = _int_version(
        contract["history"][-1].get("version"), label="history[-1].version",
    )
    if at_base is None:
        raise ValueError(
            f"cannot read the data contract at base {base!r}; refusing to fold "
            "into history that may not be this branch's")
    if top_version <= at_base:
        raise ValueError(
            f"the top entry (v{top_version}) is at or below base {base} "
            f"(v{at_base}): --rebump folds only an entry this branch added "
            "above the base's version; use --bump for a new version")
    history = list(contract["history"])
    _require_known_migration(migration, path.parent.parent.parent)
    top = dict(history[-1])
    top["adopted"] = observations.today().isoformat()
    top["note"] = note
    if migration is not None:
        top["migration"] = migration
    top["fixture"] = _newest_frozen_fixture(
        path.parent.parent.parent, top_version)
    history[-1] = top
    updated = {
        "contract_version": current_version,
        "schema_fingerprint": fingerprint(schema_dir),
        "record_schemas": len(record_schemas(schema_dir)),
        "history": history,
    }
    _write_contract(updated, schema_dir.resolve().parents[1], path)
    return updated

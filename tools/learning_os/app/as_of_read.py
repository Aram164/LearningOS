"""Execute ordinary read-only LearningOS commands against a historical snapshot (H4).

Follows Datomic's rule: past states are queried by the exact same read commands
(``inspect``, ``dossier``, ``search``, ``note-read``, ``unit-list``,
``bootstrap``, ``related``, ``resume``, etc.) rather than special one-off
queries. Every non-read operation is refused cleanly before touching disk.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import cast

from learning_os.app.pipeline import Outcome, run_cli
from learning_os.app.read_session import ReadSession
from learning_os.app.registry import REGISTRY, OperationEffects
from learning_os.derive.projection import build_backlinks, build_manifest
from learning_os.store import observations
from learning_os.store.as_of import AsOfError, AsOfResolution, materialized_as_of, resolve_as_of
from learning_os.store.fingerprint import canonical_fingerprint, seed_source_fingerprint
from learning_os.store.loader import load_repo

#: Read-only commands whose registry metadata marks ``derived-write`` solely for
#: optional cache warming. Executed under ``LOS_NO_CACHE=1`` inside the disposable
#: snapshot root so zero writes ever leave the temp directory.
_AS_OF_CACHE_ONLY_READS: frozenset[str] = frozenset({
    "note.search",
    "dossier.read",
    "status.read",
})


def _refusal_outcome(operation: str, code: str, message: str) -> Outcome:
    sys.audit("learningos.refusal", operation, "direct-refused", None, None, 2)
    return Outcome(
        commit="none",
        ok=False,
        payload=None,
        error={"code": code, "message": message},
        exit_code=2,
        receipt=None,
        replayed=False,
        stdout="",
        stderr=f"los: {message}\n",
    )


def run_as_of_cli(
    root: Path,
    target: str,
    operation: str,
    args: argparse.Namespace,
    *,
    base_ref: str = "HEAD",
) -> Outcome:
    """Run read-only ``operation`` against the verified historical state at ``target``."""
    from learning_os.app.handlers import ensure_registered

    ensure_registered(operation)
    entry = REGISTRY.get(operation)
    if entry is None:
        return _refusal_outcome(operation, "UNKNOWN_OPERATION", f"--as-of: unknown operation {operation!r}")
    if entry.effects != OperationEffects.READ and operation not in _AS_OF_CACHE_ONLY_READS:
        return _refusal_outcome(
            operation,
            "AS_OF_READ_ONLY",
            f"--as-of is read-only and refuses write operation {operation!r}; past states can only be queried with read commands",
        )

    try:
        resolution: AsOfResolution = resolve_as_of(root, target, base_ref=base_ref)
    except AsOfError as exc:
        return _refusal_outcome(operation, f"AS_OF_{exc.code.upper()}", f"--as-of {target!r}: {exc}")

    try:
        with materialized_as_of(root, resolution, overlay_current_contracts=True) as snap_root:
            prev_no_cache = os.environ.get("LOS_NO_CACHE")
            os.environ["LOS_NO_CACHE"] = "1"
            try:
                with observations.pin_now(resolution.as_of_iso):
                    repo = load_repo(snap_root)
                    snap_id = f"sha256:{canonical_fingerprint(snap_root)}"
                    seed_source_fingerprint(repo, snap_id)
                    backlinks = build_backlinks(repo, resolution.as_of_iso)
                    manifest = cast(
                        dict[str, object],
                        build_manifest(repo, resolution.as_of_iso, backlinks, enforce_contract=False),
                    )
                    session = ReadSession(snap_root)
                    with session.activate_readonly(manifest, repo):
                        return run_cli(snap_root, operation, args)
            finally:
                if prev_no_cache is None:
                    os.environ.pop("LOS_NO_CACHE", None)
                else:
                    os.environ["LOS_NO_CACHE"] = prev_no_cache
    except AsOfError as exc:
        return _refusal_outcome(operation, f"AS_OF_{exc.code.upper()}", f"--as-of {target!r}: {exc}")

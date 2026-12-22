#!/usr/bin/env python3
"""Compare every generated output of two trees, each built in its own process.

    diff_outputs.py --a TREE EXPECTED_REVISION --b TREE EXPECTED_REVISION --out DIR --policy FILE
    diff_outputs.py --recompare DIR --policy FILE

Each side runs in a fresh Python process. Before it generates anything it
records the revision it was told to expect, the revision its tree really has,
the path of the learning_os package it imported, its working directory, and the
code identity and runtime digest it recomputes with its own code. A side whose
tree is not at the expected revision, or that imported its code from another
tree, stops, and the comparison is invalid. Outputs are built in memory, so
nothing is written inside either tree.

JSON outputs are compared with a type-sensitive recursive structural diff that
distinguishes missing keys/elements from empty containers or explicit null,
empty lists from empty mappings, booleans from integers, integers from floats,
and mapping keys containing special path characters from nested structures or
list indices.

A difference blocks unless a rule of the policy explains it for an explicitly
authorized artifact and field, proved from the state of the same side:

  source_revision  Only manifest.json /_generated/source_revision, when the two
                   sides are at different commits and each matches its side's
                   recorded and expected revision.
  identity         Only manifest.identity.json fields /manifest_sha256,
                   /code_identity, and /runtime_digest, each verified against
                   what that side built or recomputed.

On each side unconditionally (whether or not files changed, and regardless of
policy rules), the side record's head must match its expected_revision,
manifest.json /_generated/source_revision must match that expected revision,
and manifest.identity.json must match that side's snapshot_id and manifest
digest.

No rule explains a whole object, and no other artifact or value is ever
explained. The tool refuses a policy that names a rule it does not implement.
`--recompare` applies the rules again to the outputs that a previous run left
in DIR, which is how the controls are run.

DIR/<side>/ holds the outputs and their digests; DIR/diff.json holds the
comparison. Exit 0: nothing blocking. 1: a blocking difference. 2: a side could
not be trusted or did not finish.
"""
import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

#: The rules this tool implements. A policy may name only these.
RULES = ("source_revision_is_the_side_own_commit", "identity_file_is_verified_on_each_side")
MANIFEST = "manifest.json"
IDENTITY = "manifest.identity.json"
AUTHORIZED_SOURCE_REVISION_TOKENS = ("_generated", "source_revision")
AUTHORIZED_IDENTITY_FIELD_TOKENS = frozenset({
    ("manifest_sha256",),
    ("code_identity",),
    ("runtime_digest",),
})
ABSENT = {"__absent__": True}


def _escape_key(key: str) -> str:
    """Injectively escape mapping keys so paths never collide across containers."""
    return key.replace("~", "~0").replace("/", "~1").replace("[", "~2").replace("]", "~3")


def format_path(tokens: tuple[str | int, ...]) -> str:
    """Format structural path tokens unambiguously (root is empty string)."""
    if not tokens:
        return ""
    parts = [f"[{token}]" if type(token) is int else _escape_key(token) for token in tokens]
    return "/" + "/".join(parts)


def json_type_name(value: object) -> str:
    """Return the JSON type name for a parsed Python value."""
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float:
        return "float"
    if type(value) is str:
        return "string"
    if type(value) is list:
        return "array"
    if type(value) is dict:
        return "object"
    return type(value).__name__


def strict_loads(text: str):
    """Parse strict JSON, rejecting non-standard constants and duplicate keys."""
    def reject_constant(token: str):
        raise ValueError(f"non-standard JSON constant: {token}")

    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj: dict[str, object] = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key!r}")
            obj[key] = val
        return obj

    return json.loads(text, parse_constant=reject_constant, object_pairs_hook=unique_pairs)


def strict_equal(left: object, right: object) -> bool:
    """Type-sensitive equality (distinguishes bool/int, int/float, list/dict, -0.0/0.0)."""
    if type(left) is not type(right):
        return False
    if type(left) is float:
        if math.isnan(left) or math.isnan(right):
            return False
        if left == 0.0 and right == 0.0:
            return math.copysign(1.0, left) == math.copysign(1.0, right)
        return left == right
    if type(left) is dict:
        if left.keys() != right.keys():
            return False
        return all(strict_equal(left[k], right[k]) for k in left)
    if type(left) is list:
        if len(left) != len(right):
            return False
        return all(strict_equal(x, y) for x, y in zip(left, right))
    return left == right


def diff_json(left: object, right: object, tokens: tuple[str | int, ...] = ()) -> list[dict]:
    """Recursively compare two parsed JSON values without lossy flattening."""
    if type(left) is not type(right):
        return [{
            "path": format_path(tokens),
            "tokens": tokens,
            "kind": "type_mismatch",
            "a": left,
            "b": right,
            "a_type": json_type_name(left),
            "b_type": json_type_name(right),
            "explained": False,
        }]
    if type(left) is dict:
        diffs: list[dict] = []
        for key in sorted(set(left) | set(right)):
            child_tokens = (*tokens, key)
            if key not in left:
                diffs.append({
                    "path": format_path(child_tokens),
                    "tokens": child_tokens,
                    "kind": "missing",
                    "a": dict(ABSENT),
                    "b": right[key],
                    "a_type": "missing",
                    "b_type": json_type_name(right[key]),
                    "explained": False,
                })
            elif key not in right:
                diffs.append({
                    "path": format_path(child_tokens),
                    "tokens": child_tokens,
                    "kind": "missing",
                    "a": left[key],
                    "b": dict(ABSENT),
                    "a_type": json_type_name(left[key]),
                    "b_type": "missing",
                    "explained": False,
                })
            else:
                diffs.extend(diff_json(left[key], right[key], child_tokens))
        return diffs
    if type(left) is list:
        diffs = []
        for index in range(max(len(left), len(right))):
            child_tokens = (*tokens, index)
            if index >= len(left):
                diffs.append({
                    "path": format_path(child_tokens),
                    "tokens": child_tokens,
                    "kind": "missing",
                    "a": dict(ABSENT),
                    "b": right[index],
                    "a_type": "missing",
                    "b_type": json_type_name(right[index]),
                    "explained": False,
                })
            elif index >= len(right):
                diffs.append({
                    "path": format_path(child_tokens),
                    "tokens": child_tokens,
                    "kind": "missing",
                    "a": left[index],
                    "b": dict(ABSENT),
                    "a_type": json_type_name(left[index]),
                    "b_type": "missing",
                    "explained": False,
                })
            else:
                diffs.extend(diff_json(left[index], right[index], child_tokens))
        return diffs
    if not strict_equal(left, right):
        return [{
            "path": format_path(tokens),
            "tokens": tokens,
            "kind": "value_mismatch",
            "a": left,
            "b": right,
            "a_type": json_type_name(left),
            "b_type": json_type_name(right),
            "explained": False,
        }]
    return []


def build(tree: Path, expected: str, out: Path, generated_at: str) -> None:
    import learning_os

    proc = subprocess.run(["git", "--no-optional-locks", "-C", str(tree), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    head = proc.stdout.strip() if proc.returncode == 0 else ""
    identity = {"expected_revision": expected, "head": head, "tree": str(tree),
                "learning_os_imported_from": str(Path(learning_os.__file__).resolve().parent),
                "cwd": os.getcwd()}
    out.mkdir(parents=True)
    (out / "identity.json").write_text(json.dumps(identity, indent=1) + "\n")
    code = str((tree / "tools" / "learning_os").resolve())
    if not expected or not head or head != expected or identity["learning_os_imported_from"] != code:
        sys.exit(f"side is not what it claims to be: expected revision {expected} and code {code}; got {identity}")
    from learning_os.store.derived.identity import digest_code_identity, runtime_digest

    # What the identity file pins about the code and the runtime, recomputed
    # here with this side's own code before anything is generated.
    identity.update(code_identity=digest_code_identity(tree), runtime_digest=runtime_digest())
    (out / "identity.json").write_text(json.dumps(identity, indent=1) + "\n")
    from learning_os.derive.projection.outputs import generate_all
    from learning_os.store.loading import load_repo

    digests = {}
    for rel, text in generate_all(load_repo(tree), generated_at).items():
        target = out / "outputs" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        digests[rel] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    (out / "inventory.json").write_text(json.dumps(digests, indent=1, sort_keys=True) + "\n")


def read(out: Path, side: str, rel: str):
    return strict_loads((out / side / "outputs" / rel).read_text(encoding="utf-8"))


def explain(changed: list, sides: dict, inventories: dict, rules: set,
            *, revisions_ok: bool, manifest_verified: bool, added: list, removed: list) -> None:
    """Mark each changed leaf that a rule proves for an authorized artifact and field."""

    def both(leaf: dict, value) -> bool:
        return all(strict_equal(leaf[side], value(side)) for side in "ab")

    for row in changed:
        if row["path"] != MANIFEST:
            continue
        for leaf in row.get("leaves", ()):
            if ("source_revision_is_the_side_own_commit" in rules
                    and revisions_ok
                    and leaf.get("tokens") == AUTHORIZED_SOURCE_REVISION_TOKENS
                    and leaf.get("kind") == "value_mismatch"
                    and not strict_equal(sides["a"]["head"], sides["b"]["head"])):
                leaf["explained"] = both(leaf, lambda side: sides[side]["head"])

    manifest_row = next((row for row in changed if row["path"] == MANIFEST), None)
    # The identity file's digest of the manifest follows from a manifest only
    # when that manifest is verified on both sides and every difference in it is explained.
    manifest_explained = (
        manifest_verified
        and MANIFEST not in added
        and MANIFEST not in removed
        and (manifest_row is None or ("leaves" in manifest_row and all(leaf["explained"] for leaf in manifest_row["leaves"])))
    )
    if "identity_file_is_verified_on_each_side" not in rules:
        return
    for row in changed:
        if row["path"] != IDENTITY:
            continue
        for leaf in row.get("leaves", ()):
            tokens = leaf.get("tokens")
            if tokens not in AUTHORIZED_IDENTITY_FIELD_TOKENS or leaf.get("kind") != "value_mismatch":
                continue
            if tokens == ("manifest_sha256",):
                leaf["explained"] = (
                    manifest_explained
                    and MANIFEST in inventories["a"]
                    and MANIFEST in inventories["b"]
                    and both(leaf, lambda side: "sha256:" + inventories[side][MANIFEST])
                )
            elif tokens == ("code_identity",):
                leaf["explained"] = (
                    all(type(sides[s].get("code_identity")) is str and bool(sides[s].get("code_identity")) for s in "ab")
                    and both(leaf, lambda side: sides[side]["code_identity"])
                )
            elif tokens == ("runtime_digest",):
                leaf["explained"] = (
                    all(type(sides[s].get("runtime_digest")) is str and bool(sides[s].get("runtime_digest")) for s in "ab")
                    and both(leaf, lambda side: sides[side]["runtime_digest"])
                )


def compare(out: Path, policy: dict) -> tuple[dict, int]:
    """Apply the policy to the outputs that two sides left in ``out``."""
    unknown = sorted(set(policy.get("rules", ())) - set(RULES))
    if unknown:
        sys.exit(f"the policy names rules this tool does not implement: {unknown}")
    rules = set(policy.get("rules", ()))
    sides = {name: strict_loads((out / name / "identity.json").read_text(encoding="utf-8")) for name in "ab"}
    inventories = {name: strict_loads((out / name / "inventory.json").read_text(encoding="utf-8")) for name in "ab"}
    a, b = inventories["a"], inventories["b"]
    for name in "ab":
        on_disk = sorted(str(path.relative_to(out / name / "outputs")).replace(os.sep, "/")
                         for path in (out / name / "outputs").rglob("*") if path.is_file())
        if on_disk != sorted(inventories[name]):
            sys.exit(f"side {name}: the files on disk do not match the inventory of its process: "
                     f"{sorted(set(on_disk) ^ set(inventories[name]))}")
    if any(hashlib.sha256((out / name / "outputs" / rel).read_bytes()).hexdigest() != digest
           for name in "ab" for rel, digest in inventories[name].items()):
        sys.exit("a body on disk does not have the digest that its side's process recorded; refusing to compare")
    added, removed = sorted(set(b) - set(a)), sorted(set(a) - set(b))
    changed = []
    for rel in sorted(set(a) & set(b)):
        if a[rel] == b[rel]:
            continue
        left, right = ((out / name / "outputs" / rel).read_text(encoding="utf-8") for name in "ab")
        try:
            parsed_left, parsed_right = strict_loads(left), strict_loads(right)
            changed.append({"path": rel, "leaves": diff_json(parsed_left, parsed_right)})
        except ValueError:
            changed.append({"path": rel, "a": left, "b": right})

    # Verify expected source revisions and identity bindings unconditionally on each side,
    # whether or not any file changed and regardless of policy rules.
    unverified = []
    revisions_ok = True
    manifest_verified = True
    for name in "ab":
        side_record = sides[name]
        expected_rev = side_record.get("expected_revision") if type(side_record) is dict else None
        head_rev = side_record.get("head") if type(side_record) is dict else None
        if type(expected_rev) is not str or not expected_rev:
            unverified.append(f"side {name}: side record lacks a valid expected_revision")
            revisions_ok = False
        if type(head_rev) is not str or not head_rev:
            unverified.append(f"side {name}: side record lacks a valid head revision")
            revisions_ok = False
        elif type(expected_rev) is str and expected_rev and not strict_equal(head_rev, expected_rev):
            unverified.append(f"side {name}: side record head does not match expected_revision")
            revisions_ok = False

        try:
            manifest = read(out, name, MANIFEST) if MANIFEST in inventories[name] else None
        except ValueError:
            manifest = None
        if type(manifest) is not dict or type(manifest.get("_generated")) is not dict:
            unverified.append(f"side {name}: {MANIFEST} is missing or has invalid _generated metadata")
            revisions_ok = False
            manifest_verified = False
            manifest_gen = {}
        else:
            manifest_gen = manifest["_generated"]
            manifest_rev = manifest_gen.get("source_revision")
            if (type(manifest_rev) is not str or not manifest_rev
                    or type(expected_rev) is not str or not expected_rev
                    or not strict_equal(manifest_rev, expected_rev)):
                unverified.append(
                    f"side {name}: {MANIFEST} _generated.source_revision does not match side {name} expected_revision"
                )
                revisions_ok = False
                manifest_verified = False

        try:
            published = read(out, name, IDENTITY) if IDENTITY in inventories[name] else None
        except ValueError:
            published = None
        if type(published) is not dict:
            unverified.append(f"side {name}: {IDENTITY} is missing or invalid JSON")
            continue

        if (type(manifest_gen.get("snapshot_id")) is not str or not manifest_gen.get("snapshot_id")
                or not strict_equal(published.get("snapshot_id"), manifest_gen.get("snapshot_id"))):
            unverified.append(f"side {name}: {IDENTITY} does not name the snapshot of the manifest built by side {name}")
        if MANIFEST not in inventories[name] or not strict_equal(
                published.get("manifest_sha256"), "sha256:" + inventories[name][MANIFEST]):
            unverified.append(f"side {name}: {IDENTITY} does not carry the digest of the manifest built by side {name}")
        if "identity_file_is_verified_on_each_side" in rules:
            for key in ("code_identity", "runtime_digest"):
                # Recomputed by the process of this side with its own code, before it generated anything.
                side_val = side_record.get(key) if type(side_record) is dict else None
                if type(side_val) is not str or not side_val or not strict_equal(published.get(key), side_val):
                    unverified.append(f"side {name}: {key} in {IDENTITY} is not what side {name} recomputed")

    explain(changed, sides, inventories, rules,
            revisions_ok=revisions_ok, manifest_verified=manifest_verified, added=added, removed=removed)
    for row in changed:
        for leaf in row.get("leaves", ()):
            leaf.pop("tokens", None)

    blocking = bool(added or removed) or bool(unverified) or any(
        "leaves" not in row or any(not leaf["explained"] for leaf in row["leaves"]) for row in changed)
    report = {"identical": not (added or removed or changed), "blocking": blocking, "rules": sorted(rules),
              "unverified": unverified, "files": {"a": len(a), "b": len(b)}, "added": added, "removed": removed,
              "changed": changed, "identities": sides,
              "verified_on_each_side": ["expected_revision", "source_revision", "snapshot_id", "manifest_sha256"] + (
                  ["code_identity", "runtime_digest"] if "identity_file_is_verified_on_each_side" in rules else [])}
    (out / "diff.json").write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps({key: (value if not isinstance(value, list) else len(value))
                      for key, value in report.items() if key not in ("identities", "rules")}))
    return report, 1 if blocking else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--side", nargs=3, metavar=("TREE", "EXPECTED", "OUT"), help=argparse.SUPPRESS)
    parser.add_argument("--a", nargs=2, metavar=("TREE", "EXPECTED"))
    parser.add_argument("--b", nargs=2, metavar=("TREE", "EXPECTED"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--generated-at", default="2026-12-21T12:00:00+01:00")
    parser.add_argument("--recompare", type=Path, help="compare again the outputs a previous run left here")
    parser.add_argument("--policy", type=Path, required=True, help="JSON file with a rules list")
    args = parser.parse_args()
    policy = json.loads(args.policy.read_text())
    if args.side:
        build(Path(args.side[0]), args.side[1], Path(args.side[2]), args.generated_at)
        return 0
    if args.recompare:
        _, code = compare(args.recompare, policy)
        return code
    scratch = args.out / "scratch-cwd"
    scratch.mkdir(parents=True)
    trusted = True
    for name, (tree, expected) in (("a", args.a), ("b", args.b)):
        # The side's own tree comes first on the path, so that is the code it imports.
        env = dict(os.environ, PYTHONPATH=str(Path(tree) / "tools") + os.pathsep + os.environ.get("PYTHONPATH", ""))
        run = subprocess.run([sys.executable, __file__, "--side", tree, expected, str(args.out / name),
                              "--generated-at", args.generated_at, "--policy", str(args.policy)],
                             env=env, cwd=scratch, capture_output=True, text=True)
        (args.out / f"{name}.log").write_text(run.stdout + run.stderr)
        trusted = trusted and run.returncode == 0
    if not trusted:
        print("diff_outputs: a side could not be trusted or did not finish. See the side logs.")
        return 2
    _, code = compare(args.out, policy)
    return code


if __name__ == "__main__":
    raise SystemExit(main())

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

A difference blocks unless a rule of the policy explains it. A rule explains a
value only by proving it from the state of the same side:

  source_revision  A source revision is the commit of the tree that built it.
  identity         The identity file names the snapshot of the manifest built
                   by the same side and carries the digest of that manifest.
                   Its digest of the manifest, its code identity and its
                   runtime digest may differ when each equals what the same
                   side built or recomputed.

No rule explains a whole object, and no other value of the identity file is
ever explained. The tool refuses a policy that names a rule it does not
implement. `--recompare` applies the rules again to the outputs that a previous
run left in DIR, which is how the controls are run.

DIR/<side>/ holds the outputs and their digests; DIR/diff.json holds the
comparison. Exit 0: nothing blocking. 1: a blocking difference. 2: a side could
not be trusted or did not finish.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

#: The rules this tool implements. A policy may name only these.
RULES = ("source_revision_is_the_side_own_commit", "identity_file_is_verified_on_each_side")
SOURCE_REVISION_PATHS = ("/_generated/source_revision", "/source_revision")
IDENTITY = "manifest.identity.json"


def leaves(value, path=""):
    """Flatten parsed JSON to ``{path: scalar}``."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, f"{path}/{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, f"{path}/[{index}]")
    else:
        yield path, value


def build(tree: Path, expected: str, out: Path, generated_at: str) -> None:
    import learning_os

    head = subprocess.run(["git", "--no-optional-locks", "-C", str(tree), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    identity = {"expected_revision": expected, "head": head, "tree": str(tree),
                "learning_os_imported_from": str(Path(learning_os.__file__).resolve().parent),
                "cwd": os.getcwd()}
    out.mkdir(parents=True)
    (out / "identity.json").write_text(json.dumps(identity, indent=1) + "\n")
    code = str((tree / "tools" / "learning_os").resolve())
    if head != expected or identity["learning_os_imported_from"] != code:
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
    return json.loads((out / side / "outputs" / rel).read_text(encoding="utf-8"))


def explain(changed: list, sides: dict, inventories: dict, rules: set) -> None:
    """Mark each changed leaf that a rule proves from the state of the same side."""

    def both(leaf: dict, value) -> bool:
        return all(leaf[side] == value(side) for side in "ab")

    for row in changed:
        for leaf in row.get("leaves", ()):
            if "source_revision_is_the_side_own_commit" in rules and leaf["path"] in SOURCE_REVISION_PATHS:
                leaf["explained"] = sides["a"]["head"] != sides["b"]["head"] and both(
                    leaf, lambda side: sides[side]["head"])
    manifest_row = next((row for row in changed if row["path"] == "manifest.json"), {"leaves": []})
    # The identity file's digest of the manifest follows from a manifest only
    # when every value in which that manifest differs is itself explained.
    manifest_explained = all(leaf["explained"] for leaf in manifest_row.get("leaves", ()))
    if "identity_file_is_verified_on_each_side" not in rules:
        return
    for row in changed:
        if row["path"] != IDENTITY:
            continue
        for leaf in row.get("leaves", ()):
            if leaf["path"] == "/manifest_sha256":
                leaf["explained"] = manifest_explained and both(
                    leaf, lambda side: "sha256:" + inventories[side]["manifest.json"])
            elif leaf["path"] == "/code_identity":
                leaf["explained"] = both(leaf, lambda side: sides[side].get("code_identity"))
            elif leaf["path"] == "/runtime_digest":
                leaf["explained"] = both(leaf, lambda side: sides[side].get("runtime_digest"))


def compare(out: Path, policy: dict) -> tuple[dict, int]:
    """Apply the policy to the outputs that two sides left in ``out``."""
    unknown = sorted(set(policy.get("rules", ())) - set(RULES))
    if unknown:
        sys.exit(f"the policy names rules this tool does not implement: {unknown}")
    rules = set(policy.get("rules", ()))
    sides = {name: json.loads((out / name / "identity.json").read_text()) for name in "ab"}
    inventories = {name: json.loads((out / name / "inventory.json").read_text()) for name in "ab"}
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
            x, y = dict(leaves(json.loads(left))), dict(leaves(json.loads(right)))
            changed.append({"path": rel, "leaves": [
                {"path": key, "a": x.get(key), "b": y.get(key), "explained": False}
                for key in sorted(set(x) | set(y)) if x.get(key) != y.get(key)]})
        except ValueError:
            changed.append({"path": rel, "a": left, "b": right})
    explain(changed, sides, inventories, rules)
    # What each identity file must say about its own side, whether or not the file changed.
    unverified = []
    for name in "ab":
        published = read(out, name, IDENTITY)
        manifest = read(out, name, "manifest.json")
        if published.get("snapshot_id") != manifest["_generated"].get("snapshot_id"):
            unverified.append(f"side {name}: {IDENTITY} does not name the snapshot of the manifest built by side {name}")
        if published.get("manifest_sha256") != "sha256:" + inventories[name]["manifest.json"]:
            unverified.append(f"side {name}: {IDENTITY} does not carry the digest of the manifest built by side {name}")
        if "identity_file_is_verified_on_each_side" in rules:
            for key in ("code_identity", "runtime_digest"):
                # Recomputed by the process of this side with its own code, before it generated anything.
                if published.get(key) != sides[name].get(key) or sides[name].get(key) is None:
                    unverified.append(f"side {name}: {key} in {IDENTITY} is not what side {name} recomputed")
    blocking = bool(added or removed) or bool(unverified) or any(
        "leaves" not in row or any(not leaf["explained"] for leaf in row["leaves"]) for row in changed)
    report = {"identical": not (added or removed or changed), "blocking": blocking, "rules": sorted(rules),
              "unverified": unverified, "files": {"a": len(a), "b": len(b)}, "added": added, "removed": removed,
              "changed": changed, "identities": sides,
              "verified_on_each_side": ["snapshot_id", "manifest_sha256"] + (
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

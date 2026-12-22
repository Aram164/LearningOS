#!/usr/bin/env python3
"""Phase 0, step 0E: run the committed world comparator directly and keep its output.

It reuses the helpers of tests/test_arch_world.py to build and capture the same
synthetic rich world that file uses. Nothing comes from a live vault or from
private materials. Every run gets its own empty work directory under WORK,
which this session owns and removes afterwards.
"""
import json
import shutil
import sys
from pathlib import Path


def main() -> int:
    core, out, work = (Path(arg) for arg in sys.argv[1:4])
    # This process reads the candidate's code, and proves it through the audit shim.
    sys.path.insert(0, str(core / "tools"))
    sys.path.insert(0, str(core / "tests"))
    import test_arch_world as t

    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    worlds = out / "worlds"
    worlds.mkdir(exist_ok=True)
    # Earlier attempts of this driver leave a world behind; the capture tool refuses a non-empty directory.
    shutil.rmtree(worlds / "synthetic-rich", ignore_errors=True)
    shutil.rmtree(worlds / "synthetic-rich-materials", ignore_errors=True)
    root = t._build_committed_world(work / "world-container")
    captured = t._capture(root, worlds / "synthetic-rich")
    assert captured.returncode == 0, captured.stderr[-2000:]
    world = worlds / "synthetic-rich"
    materials = worlds / "synthetic-rich-materials"
    shutil.copytree(root.parent / "materials", materials, symlinks=True)
    baseline, witness = "86124cfe8c33845ce9495f8f74c069b4fc8a430d", "ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07"
    results = {}

    def run(label, cwd, world_dir, base, candidate, mats, expect):
        directory = work / f"runs-{label}"
        proc = t._compare(cwd, world_dir, base, candidate, mats, directory)
        (out / f"{label}.stdout.txt").write_text(proc.stdout, encoding="utf-8")
        (out / f"{label}.stderr.txt").write_text(proc.stderr, encoding="utf-8")
        try:
            report = json.loads(proc.stdout)
        except ValueError:
            report = {}
        differences = report.get("differences", [])
        verdict = expect(proc.returncode, differences, proc.stderr, report)
        results[label] = {"exit": proc.returncode, "differences": differences,
                          "world_or_materials_message": proc.stderr.strip()[-200:],
                          "left_in_work_dir": sorted(p.name for p in directory.iterdir()) if directory.is_dir() else "work dir removed",
                          "verdict": "AS EXPECTED" if verdict else "NOT AS EXPECTED"}
        print(f"{label:26} exit {proc.returncode}  differences={differences[:3]}  {results[label]['verdict']}  left={results[label]['left_in_work_dir']}")

    tampered = work / "tampered" / "world"
    shutil.copytree(world, tampered, symlinks=True)
    target = tampered / "data" / "knowledge" / "concepts.yaml"
    blob = bytearray(target.read_bytes())
    blob[0] ^= 0x01
    target.write_bytes(bytes(blob))
    rel = t._first_present_material({"dir": world, "materials": root.parent / "materials"})
    bad_materials = work / "materials-changed"
    shutil.copytree(materials, bad_materials, symlinks=True)
    blob = bytearray((bad_materials / rel).read_bytes())
    blob[len(blob) // 2] ^= 0x01
    (bad_materials / rel).write_bytes(bytes(blob))

    clone = t._scratch_clone(work / "clone-projection")
    clone_head = t._git(clone, "rev-parse", "HEAD").stdout.strip()
    tallies = clone / "tools/learning_os/derive/projection/projection/tallies.py"
    text = tallies.read_text(encoding="utf-8")
    old = '"inbox_items": inbox_items,'
    assert text.count(old) == 1
    tallies.write_text(text.replace(old, '"inbox_items": inbox_items + 1,'), encoding="utf-8")
    t._git(clone, "commit", "-qam", "Phase 0 control: shift the projected inbox count")
    projection_candidate = t._git(clone, "rev-parse", "HEAD").stdout.strip()

    import re
    from learning_os.store.contracts.manifest_contract import declared_version
    bump = t._scratch_clone(work / "clone-contract")
    bump_head = t._git(bump, "rev-parse", "HEAD").stdout.strip()
    current = declared_version(bump)
    schema = bump / "system/contracts" / f"manifest-v{current}.schema.json"
    text = schema.read_text(encoding="utf-8").replace(f"manifest-v{current}.schema.json", f"manifest-v{current + 1}.schema.json")
    text = re.subn(rf'("contract_version": \{{\s*"const": ){current}', rf"\g<1>{current + 1}", text)[0]
    (bump / "system/contracts" / f"manifest-v{current + 1}.schema.json").write_text(text, encoding="utf-8")
    raised = subprocess_run(sys.executable, str(bump / "tools/manifest_contract.py"), "--bump", "--note", "Phase 0 control", cwd=bump)
    assert raised.returncode == 0, raised.stderr[-1500:]
    t._git(bump, "add", "-A")
    t._git(bump, "commit", "-qm", "Phase 0 control: bump the manifest contract")
    bump_candidate = t._git(bump, "rev-parse", "HEAD").stdout.strip()

    run("self-compare-head", core, world, "HEAD", "HEAD", materials,
        lambda code, diff, err, rep: code == 0 and rep.get("identical") is True)
    run("baseline-vs-witness", core, world, baseline, witness, materials,
        lambda code, diff, err, rep: code == 0 and rep.get("identical") is True
        and rep.get("candidate", {}).get("revision") == witness and rep.get("baseline", {}).get("revision") == baseline)
    run("control-tampered-data", core, tampered, "HEAD", "HEAD", materials,
        lambda code, diff, err, rep: code == 2 and "world corrupted" in err)
    run("control-projection-change", clone, world, clone_head, projection_candidate, materials,
        lambda code, diff, err, rep: code == 1 and "manifest:counts.inbox_items" in diff)
    run("control-changed-material", core, world, "HEAD", "HEAD", bad_materials,
        lambda code, diff, err, rep: code == 2 and rel in err)
    run("control-contract-bump", bump, world, bump_head, bump_candidate, materials,
        lambda code, diff, err, rep: code == 1 and "contract:contract_version" in diff and rep.get("semantic", {}).get("equal") is True)

    for name in ("self-compare-head", "baseline-vs-witness"):
        report = json.loads((out / f"{name}.stdout.txt").read_text(encoding="utf-8"))
        results[name]["revisions"] = {"baseline": report["baseline"]["revision"], "candidate": report["candidate"]["revision"]}
        results[name]["metadata_checks"] = {"baseline": report["baseline"]["checks"], "candidate": report["candidate"]["checks"]}
    results["world"] = {"source": "tests/conftest.py build_mini_repo + tests/scenario_fixtures.py rich_world, committed once",
                        "captured_with": "tools/capture_world.py", "materials": "the fixture's own synthetic materials",
                        "contains_private_material": False}
    results["all_as_expected"] = all(row["verdict"] == "AS EXPECTED" for key, row in results.items() if key != "world")
    (out / "compare-world-results.json").write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    print("ALL AS EXPECTED" if results["all_as_expected"] else "SOME RUN NOT AS EXPECTED")
    return 0 if results["all_as_expected"] else 1


def subprocess_run(*argv: str, cwd: Path):
    import subprocess
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=300, cwd=str(cwd))


if __name__ == "__main__":
    raise SystemExit(main())

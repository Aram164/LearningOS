"""Publish only the evidence needed by downstream jobs. Fail without echoing inputs."""

import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

DENIED = re.compile(rb"/Users/|/var/folders/|M2_PRIVATE_CANARY|BEGIN [A-Z ]*PRIVATE KEY|gh[pousr]_[A-Za-z0-9]{30}")
AUDIT = set("""event operation root case paths expect_crash mode pid token argv resolved_paths phase
render writer_line writer delegated_owner anonymous_pipe writer_file caller state_anchored
receipts_before state_dir ppid subtree_paths new_receipts capture_ok""".split())
SITE = set("operation site code class kind exit_code".split())
PLUGIN = {"main.js", "manifest.json", "styles.css", "build-info.json"}


def require(ok):
    if not ok:
        raise ValueError


def inspect_file(p, kind):
    require(p.is_file() and not p.is_symlink() and p.stat().st_nlink == 1)
    raw = p.read_bytes()
    require(not DENIED.search(raw))
    raw.decode("utf8")
    if kind in {"seatbelt", "junit"}:
        require(re.fullmatch(r"(seatbelt|junit-[\w-]+)\.xml", p.name))
        # The gate needs test identity and outcome only, even after failures.
        tree = ET.fromstring(raw)
        out = ET.Element("testsuite")
        for case in tree.iter("testcase"):
            new = ET.SubElement(out, "testcase", {k: case.attrib[k] for k in ("classname", "name")})
            for result in case:
                if result.tag in {"failure", "error", "skipped"}:
                    ET.SubElement(new, result.tag)
        require(len(out))
        p.write_bytes(ET.tostring(out, encoding="utf-8"))
    elif kind == "population":
        if p.name == "cases.txt":
            require(all(re.fullmatch(rb"[\w.:/-]+", line) for line in raw.splitlines()))
        elif p.name == "sites.jsonl.attribution.json":
            require(isinstance(json.loads(raw), dict))
        else:
            require(re.fullmatch(r"[\w.-]+\.jsonl", p.name))
            sites = p.name == "sites.jsonl"
            lines = []
            for line in raw.splitlines():
                row = json.loads(line)
                require(isinstance(row, dict) and row.keys() <= (SITE if sites else AUDIT))
                if not sites:
                    require("event" in row)
                    # Only the tool identity is used by the ownership checks.
                    if "argv" in row:
                        row["argv"] = row["argv"][:1]
                    row.pop("render", None)
                lines.append(json.dumps(row) + "\n")
            p.write_text("".join(lines))


def check(kind, base):
    if kind == "fixtures":
        # Compare added program fixtures against source identifiers without
        # publishing matching lines. The base is resolved by the shard job.
        repo = Path("repository")
        ids = {p.name.encode() for p in (repo / "curriculum/modules").glob("module-*") if p.is_dir()}
        diff = subprocess.check_output(["git", "diff", "--no-ext-diff", "--no-textconv",
                                        "--unified=0", sys.argv[2], "HEAD", "--", "tests/fixtures"], cwd=repo)
        for line in diff.splitlines():
            if line.startswith(b"+"):
                require(not DENIED.search(line) and not any(i in line for i in ids))
            require(not line.startswith(b"Binary files "))
    elif kind == "population":
        roots = [*base.glob("site-witness*"), *base.glob("operational-audit*")]
        require(roots)
        for directory in roots:
            if directory.is_symlink():
                require(directory.name.endswith("current") and directory.resolve() in roots)
                continue
            require(directory.is_dir())
            for p in directory.iterdir():
                inspect_file(p, kind)
    else:
        require(base.is_dir() and not base.is_symlink())
        files = list(base.rglob("*"))
        require(files)
        if kind == "pair":
            require({p.relative_to(base).as_posix() for p in files} ==
                    {"pair-receipt.json", "plugin"} | {"plugin/" + n for n in PLUGIN})
        for p in files:
            if p == base / "plugin" and kind == "pair":
                require(p.is_dir() and not p.is_symlink())
                continue
            inspect_file(p, kind)


if __name__ == "__main__":
    try:
        check(sys.argv[1], Path(sys.argv[2]).resolve())
    except Exception:
        sys.exit("Artifact privacy or integrity check failed. Upload blocked.")

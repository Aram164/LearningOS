"""What the program remembers never changes what it says.

Four shortcuts make a save fast: YAML that was read before is not read again,
a record that satisfied its schema is not checked again, the ledgers are
written by LibYAML or entry by entry, and a path without a link is its own real
path. Each is compared here with the long way round, on real and random input.
"""

from __future__ import annotations

import copy
import datetime as dt
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from remembering import forget, later_command

from learning_os.app import check
from learning_os.derive.semantics import lineage
from learning_os.derive.validation import validate
from learning_os.derive.validation.core import Validator
from learning_os.store import digests, layout
from learning_os.store.contracts import by_parts
from learning_os.store.derived import code_files
from learning_os.store.derived import remembered as memory
from learning_os.store.derived.remembered import Remembered, survives_json
from learning_os.store.loader import load_repo
from learning_os.store.loading import yamlio

# ------------------------------------------------------------------ the memory


@pytest.mark.parametrize("value", [
    (1, 2), {"a": (1,)}, {1: "a"}, float("nan"), [float("inf")], {"d": dt.date(2026, 12, 25)}, {1, 2}])
def test_what_json_would_change_is_not_remembered(value):
    kept = Remembered("test", "pin")
    kept.put("question", value)
    assert not survives_json(value)
    assert not kept.knows("question")


def test_every_answer_is_a_copy_of_its_own():
    kept = Remembered("test", "pin")
    kept.put("question", {"list": [1, "two", None, True, 2.5]})
    first = kept.get("question")
    first["list"].append("changed by the reader")
    assert kept.get("question") == {"list": [1, "two", None, True, 2.5]}


def test_only_what_a_command_used_is_kept(tmp_path: Path):
    old = Remembered("test", "pin")
    old.put("a", 1)
    old.put("b", "two\nlines\tand a tab \u2028 \U0001F600")
    old.keep(tmp_path)
    later = Remembered("test", "pin")
    later.read(tmp_path)
    assert later.get("b") == "two\nlines\tand a tab \u2028 \U0001F600"
    before = os.stat(tmp_path / "generated/derived-state/test.memory").st_mtime_ns
    later.keep(tmp_path)
    assert os.stat(tmp_path / "generated/derived-state/test.memory").st_mtime_ns == before, \
        "nothing new was learned, so nothing is written"
    later.put("c", 3)
    later.keep(tmp_path)
    last = Remembered("test", "pin")
    last.read(tmp_path)
    assert (last.get("a"), last.get("b") is not None, last.get("c")) == (None, True, 3)
    other = Remembered("test", "another program")
    other.read(tmp_path)
    assert not other.knows("b")


@pytest.mark.parametrize("text", [
    "a: 2026-12-25\nb: [1, 2.5, null, yes]\nc: {d: 2026-12-25T10:00:00Z}\n",
    "- a\n- {b: c}\n", "plain words\n", "", "null\n", "a: &x [1]\nb: *x\n", "1: integer key\n",
    "a: .nan\n", "a: !!set {x: null}\n"])
def test_yaml_says_the_same_the_second_time(text: str):
    forget()
    first = yamlio.parsed_yaml(text)
    assert repr(yamlio.parsed_yaml(text)) == repr(first) == repr(
        yamlio._normalize(yamlio._safe_yaml(text)))


@pytest.mark.parametrize("text", ["a: 1\na: 2\n", "a: [1\n", "\x00"])
def test_yaml_with_an_error_reports_it_every_time(text: str):
    for _ in range(2):
        with pytest.raises(yaml.YAMLError):
            yamlio.parsed_yaml(text)


# ------------------------------------------- which program files an answer is from


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the executing package that a test may change."""
    copied = tmp_path / "learning_os"
    shutil.copytree(code_files._executing_package(), copied,
                    ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(code_files, "_executing_package", lambda: copied)
    return copied


@pytest.mark.parametrize("name", sorted(memory._ANSWERED_BY))
def test_the_files_behind_an_answer_are_all_that_python_loads(name: str):
    entries = memory._ANSWERED_BY[name]
    behind = code_files.files_behind(entries)
    assert behind is not None, f"{name}: one of the files imports what its text does not name"
    modules = ", ".join("learning_os." + entry[:-3].replace("/", ".") for entry in entries)
    said = subprocess.run(
        [sys.executable, "-c", f"import sys, {modules}\nfor name, module in list(sys.modules.items()):\n"
         "    if name.split('.')[0] == 'learning_os': print(module.__file__)"],
        capture_output=True, text=True, check=True, cwd=code_files._executing_package().parent)
    base = code_files._executing_package()
    loaded = {Path(line).resolve().relative_to(base).as_posix() for line in said.stdout.splitlines()}
    assert loaded <= behind
    assert len(behind) < len(list(base.rglob("*.py"))) * 2 / 3, "it would be the whole program"


def test_a_change_elsewhere_in_the_program_keeps_every_answer(program: Path):
    before = {name: code_files.digest_code_behind(row) for name, row in memory._ANSWERED_BY.items()}
    (program / "adapters" / "obsidian_chat.py").write_text("changed = True\n", encoding="utf-8")
    (program / "new_module.py").write_text("", encoding="utf-8")
    assert before == {name: code_files.digest_code_behind(row)
                      for name, row in memory._ANSWERED_BY.items()}


def test_a_change_behind_an_answer_drops_exactly_the_answers_it_is_behind(program: Path):
    files = sorted(path.relative_to(program).as_posix() for path in program.rglob("*.py"))
    behind = {name: code_files.files_behind(row) for name, row in memory._ANSWERED_BY.items()}
    before = {name: code_files.digest_code_behind(row) for name, row in memory._ANSWERED_BY.items()}
    rng = random.Random(50)
    for changed in [*rng.sample(files, 44), "store/loading/yamlio.py", "store/contracts/by_parts.py",
                    "derive/semantics/lineage.py", "derive/validation/materials.py",
                    "derive/validation/core.py", "store/contracts/json_schema.py"]:
        text = (program / changed).read_text(encoding="utf-8")
        (program / changed).write_text(text + "\n# one more line\n", encoding="utf-8")
        after = {name: code_files.digest_code_behind(row) for name, row in memory._ANSWERED_BY.items()}
        (program / changed).write_text(text, encoding="utf-8")
        assert {name for name in after if after[name] != before[name]} == {
            name for name in behind if changed in (behind[name] or set())}, changed


@pytest.mark.parametrize("line", [
    "from . import something", "from learning_os.store import *", "__import__(name)",
    "import importlib\nimportlib.import_module(name)", "exec(text)", "broken ("])
def test_an_import_nobody_can_follow_makes_it_the_whole_program(program: Path, line: str):
    entry = memory._ANSWERED_BY["parsed-yaml"]
    path = program / entry[0]
    path.write_text(path.read_text(encoding="utf-8") + f"\n\ndef later(name, text):\n    {line}\n"
                    if "*" not in line and "\n" not in line else line + "\n", encoding="utf-8")
    assert code_files.files_behind(entry) is None
    assert code_files.digest_code_behind(entry) == code_files.digest_executing_code_tree()
    assert code_files.files_behind(("no/such/file.py",)) is None


# ------------------------------------------------------- satisfied, part by part


def _asked(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Validator, str, object]]:
    """Every document one validation checks, with the schema it is checked against."""
    asked: list[tuple[Validator, str, object]] = []
    original = Validator._schema_check

    def noted(self, name: str, instance, where: str):
        original(self, name, instance, where)
        if name in self._validators:
            asked.append((self, name, instance))

    monkeypatch.setattr(Validator, "_schema_check", noted)
    validate(load_repo(root), online=False)
    monkeypatch.setattr(Validator, "_schema_check", original)
    return asked


def _spots(value: object, path: tuple = ()) -> list[tuple]:
    inside = value.items() if isinstance(value, dict) else enumerate(value) \
        if isinstance(value, list) else ()
    return [path, *(spot for name, item in inside for spot in _spots(item, (*path, name)))]


def _damaged(value: object, rng: random.Random) -> object:
    """One copy of ``value`` with one random spot changed, removed, doubled or added."""
    value = copy.deepcopy(value)
    spots = [spot for spot in _spots(value) if spot]
    if not spots:
        return rng.choice([None, 7, "x", [], {}])
    *above, last = rng.choice(spots)
    parent = value
    for step in above:
        parent = parent[step]
    how = rng.choice(["remove", "change", "change", "change", "double", "add", "retype"])
    if how == "remove":
        del parent[last]
    elif how == "double" and isinstance(parent, list):
        parent.append(copy.deepcopy(parent[last]))
    elif how == "add" and isinstance(parent, dict):
        parent["x_unknown"] = 1
    elif how == "retype":
        parent[last] = (parent[last],)
    else:
        parent[last] = rng.choice([None, True, 0, -3, 2.5, "", "zzz", "2026-13-45", [], {}, [1, 1],
                                   {"x": 1}, "concept-nowhere", "a b/c~d"])
    return value


@pytest.mark.parametrize("large", [0, 50_000], ids=["always by parts", "as shipped"])
def test_satisfied_is_never_said_where_the_schema_says_no(
        mini_repo: Path, monkeypatch: pytest.MonkeyPatch, large: int):
    monkeypatch.setattr(by_parts, "_LARGE", large)
    asked = _asked(mini_repo, monkeypatch)
    assert len({name for _, name, _ in asked}) > 5
    rng = random.Random(20261225)
    answers = Remembered("test", "pin")
    outcomes = {True: 0, False: 0}
    for turn in range(900):
        validator, name, document = rng.choice(asked)
        checker = validator._validators[name]
        shown = document if turn % 5 == 0 else _damaged(document, rng)
        said = by_parts.satisfies(checker, shown, schema_key=name, memory=answers)
        assert said == checker.is_valid(shown), (name, shown)
        # The second time the memory answers, and it answers the same.
        assert by_parts.satisfies(checker, shown, schema_key=name, memory=answers) == said
        outcomes[said] += 1
    assert min(outcomes.values()) > 150, outcomes


def test_a_schema_with_other_words_is_checked_as_a_whole():
    """Splitting is only right for rules that look at one part at a time."""
    from jsonschema import Draft202012Validator

    big = "x" * 60_000
    for schema, value in (
        ({"type": "object", "properties": {"a": {}, "b": {}}, "maxProperties": 1}, {"a": big, "b": 1}),
        ({"type": "object", "properties": {"a": {}}, "not": {"required": ["a"]}}, {"a": big}),
        ({"type": "array", "items": {}, "contains": {"const": 1}}, [big]),
        ({"type": "array", "prefixItems": [{"const": 1}], "items": {}}, [big]),
        ({"type": "array", "items": {}, "uniqueItems": True}, [big, big]),
        ({"type": "object", "properties": {}, "patternProperties": {"^a": {"const": 1}}}, {"a": big}),
        ({"type": "object", "properties": {}, "propertyNames": {"maxLength": 0}}, {"a": big}),
        ({"type": "object", "properties": {"a": False}}, {"a": big}),
        ({"type": "object", "properties": {}, "additionalProperties": False}, {"a": big}),
        ({"type": "object", "properties": {}, "required": ["b"]}, {"a": big}),
        (False, {"a": big}),
    ):
        for always_new in (False, True):
            assert not by_parts.satisfies(
                Draft202012Validator(schema), value, schema_key="k",
                memory=Remembered("test", "pin"), always_new=always_new), schema


# ------------------------------------------------------------- the two ledgers


def _claims(count: int, rng: random.Random) -> dict[str, lineage.ClaimLineage]:
    words = ["plain", "chapter 3: sums", "“quoted” — 0.19.1\n documentation", "🐛 LLDB", "#hash",
             "é" * 90, "a " * 60, "- dash", "2026-12-25", "null", "tab\there", "x\u2028y"]
    return {f"covers:route-{n}": lineage.record_claim(
        claim_id=f"covers:route-{n}", claim_kind=lineage.CLAIM_KINDS[0], statement=rng.choice(words),
        revisions={f"unit-{n}": n + 1}, source_hashes={rng.choice(words): "sha256:" + "a" * 64},
        evidence=rng.sample(words, 3), judged_by=rng.choice(words),
        admitted_by={"request_id": f"request-{n}", "idempotency_key": rng.choice(words)},
    ) for n in range(count)}


def test_the_claim_ledger_reads_the_same_with_remembered_entries(tmp_path: Path):
    records = _claims(40, random.Random(7))
    whole = yaml.safe_dump({
        "schema_version": lineage.LEDGER_SCHEMA_VERSION, "type": lineage.LEDGER_TYPE,
        "records": {key: lineage.to_dict(records[key]) for key in sorted(records)},
    }, sort_keys=False, allow_unicode=True)
    forget()
    assert lineage.dump_ledger(records, tmp_path) == whole
    later_command(tmp_path)
    assert lineage.dump_ledger(records, tmp_path) == whole
    assert yaml.safe_load(lineage.dump_ledger({}))["records"] == {}


def test_libyaml_writes_ledger_rows_byte_for_byte_and_loses_no_text():
    rng = random.Random(11)
    rows = {f"key-{n:03}": {
        "request_id": f"request-{n}", "capability": "unit.map.import", "channel": "operator",
        "intent_sha256": f"sha256:{rng.getrandbits(256):064x}",
        "transaction_id": f"transaction-20261225-{n:06}-001",
        "receipt_path": f"operations/transactions/transaction-20261225-{n:06}-001.yaml",
        "revisions": {f"unit-m2-sad-l{n:02}": n}, "snapshot_before": f"sha256:{n:064x}"}
        for n in range(200)}
    options = {"sort_keys": False, "allow_unicode": True}
    assert yamlio.fast_dump(rows, **options) == yaml.safe_dump(rows, **options)
    pieces = ["a", " ", ":", "\n", "\t", "é", "😀", "\u2028", "\x85", "#", "'", '"', "%", "yes", "1.5"]
    for _ in range(500):
        odd = {"".join(rng.choices(pieces, k=9)): "".join(rng.choices(pieces, k=30))}
        assert yaml.safe_load(yamlio.fast_dump(odd, **options)) == odd


# --------------------------------------------------- paths without and with links


def _tree(base: Path, rng: random.Random) -> tuple[Path, Path]:
    root, outside = base / "root", base / "outside"
    folders = [root, root / "a", root / "a/b", root / "c", outside, outside / "d"]
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "file.md").write_text(folder.name, encoding="utf-8")
    for n in range(7):
        at = rng.choice(folders[:4]) / f"link{n}"
        to = rng.choice([*folders, *(folder / "file.md" for folder in folders),
                         root / "missing", root / f"a/link{rng.randrange(7)}", at])
        at.symlink_to(to if rng.random() < .5 else os.path.relpath(to, at.parent))
    return root, outside


def _outcome(call) -> object:
    try:
        result = call()
    except (OSError, ValueError, RuntimeError) as exc:
        return type(exc).__name__
    return [str(part) if isinstance(part, Path) else part for part in result] \
        if isinstance(result, tuple) else str(result)


def test_paths_come_out_as_a_full_resolution_would_say(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from learning_os.store.contracts import write_scopes

    rng = random.Random(3)
    steps = ["a", "b", "c", "d", "file.md", "missing", "..", ".", "outside", *(f"link{n}" for n in range(7))]
    seen: dict[str, int] = {}
    for turn in range(25):
        root, _ = _tree(tmp_path / str(turn), rng)
        for _ in range(60):
            tail = os.sep.join(rng.choices(steps, k=rng.randint(1, 4)))
            path = rng.choice([root / tail, Path(f"{root}/{tail}"), root.parent / tail])
            strict = rng.random() < .5
            calls = (
                lambda: layout.resolved_inside(root, path, strict=strict),  # noqa: B023
                lambda: layout.resolve_symlinks_inside(root, path, strict=strict),  # noqa: B023
                lambda: write_scopes.write_target(root, path),  # noqa: B023
                lambda: digests._key_and_stat(root, path),  # noqa: B023
            )
            digests.clear()
            if path.is_file():
                # A key the cache knows is the only one that needs the proof.
                digests._CONTENT[(str(root.resolve()), os.path.relpath(path, root))] = None
            short = [_outcome(call) for call in calls]
            with monkeypatch.context() as patch:
                for module in (layout, write_scopes, digests):
                    patch.setattr(module, "plain_below", lambda *_: None)
                assert [_outcome(call) for call in calls] == short, (path, strict)
            for one in short:
                seen["refused" if isinstance(one, str) and "/" not in one else "answered"] = 1
    digests.clear()
    assert set(seen) == {"refused", "answered"}


def test_a_relative_root_means_the_folder_the_program_stands_in(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("one", "two"):
        (tmp_path / name / "root").mkdir(parents=True)
        (tmp_path / name / "root" / "file.md").write_text(name, encoding="utf-8")
        monkeypatch.chdir(tmp_path / name)
        found = layout.resolved_inside(Path("root"), Path("root/file.md"))
        assert found.read_text(encoding="utf-8") == name


# -------------------------------------------------------------- the staged copy


def _listing(folder: Path) -> dict[str, tuple]:
    found = {}
    for path in sorted(folder.rglob("*")):
        seen = path.lstat()
        found[str(path.relative_to(folder))] = (
            seen.st_mode, os.readlink(path) if path.is_symlink() else
            path.read_bytes() if path.is_file() else None,
            None if path.is_dir() else seen.st_mtime_ns)
    return found


def test_a_cloned_copy_is_the_plain_copy(mini_repo: Path, monkeypatch: pytest.MonkeyPatch):
    odd = mini_repo / "knowledge" / "notes" / "ünï côde 😀"
    odd.mkdir()
    (odd / "empty folder").mkdir()
    (odd / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (odd / "run.sh").chmod(0o750)
    (odd / "inside").symlink_to("run.sh")
    (odd / "nowhere").symlink_to("missing")
    gone = [odd / "run.sh", mini_repo / "knowledge" / "notes" / "mathematics"]
    writes = {mini_repo / "knowledge" / "new" / "note.md": "text", odd / "raw.bin": b"\x00\xff"}
    before = _listing(mini_repo)

    def staged() -> dict[str, tuple]:
        with check.staged_shadow(mini_repo, writes, gone) as shadow:
            listing = _listing(shadow)
        return {name: row[:2] if name.endswith(("note.md", "raw.bin")) else row
                for name, row in listing.items()}

    cloned = staged()
    monkeypatch.setattr(check.sys, "platform", "elsewhere")
    assert staged() == cloned
    assert not {"tools", "generated", ".git"} & {name.split("/")[0] for name in cloned}
    assert not [name for name in cloned if "mathematics" in name or name.endswith("run.sh")]
    assert _listing(mini_repo) == before, "the copy is written to, never the repository"


# ---------------------------------------------------------- the whole validation


def test_a_damaged_repository_is_reported_the_same_with_and_without_memory(
        mini_repo: Path, monkeypatch: pytest.MonkeyPatch):
    """Damage any file in any way: both ways say the same words."""
    rng = random.Random(41)
    files = sorted(path for top in ("curriculum", "knowledge", "work", "operations")
                   for path in (mini_repo / top).rglob("*") if path.is_file())

    def said() -> list | str:
        digests.clear()
        try:
            return [(i.severity, i.code, i.message, i.path)
                    for i in validate(load_repo(mini_repo), online=False)]
        except Exception as exc:  # noqa: BLE001 - whatever it is, both must raise it
            return f"{type(exc).__name__}: {exc}"

    start, changed = said(), 0
    for turn in range(45):
        path = rng.choice(files)
        whole = path.read_bytes()
        lines = whole.split(b"\n")
        at = rng.randrange(len(lines))
        path.write_bytes(rng.choice([
            b"", whole[:rng.randrange(len(whole) + 1)], whole + b"\nnot: [closed\n",
            b"\n".join(lines[:at] + lines[at + 1:]), b"\n".join(lines[:at] + [lines[at]] + lines[at:]),
            b"\n".join([*lines[:at], lines[at].split(b":")[0] + b": 7", *lines[at + 1:]]),
            whole.replace(b"-", b"_", 1), whole + b"\n{}\n"]))
        if turn % 3 == 0:
            later_command(mini_repo)
        warm = said()
        with monkeypatch.context() as patch:
            patch.setenv("LOS_NO_CACHE", "1")
            assert said() == warm, path
        changed += warm != start
        path.write_bytes(whole)
    assert changed > 15
    assert said() == start


# ---------------------------------------------- Stage 1A lazy pinning & LRU cap


def test_stage1a_absent_memory_skips_code_tree_and_metadata_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.metadata

    forget()
    code_tree_calls = 0
    metadata_calls = 0

    def fail_code_tree(*_a, **_kw):
        nonlocal code_tree_calls
        code_tree_calls += 1
        raise AssertionError("digest_executing_code_tree must not run when .memory is absent")

    def fail_metadata(*_a, **_kw):
        nonlocal metadata_calls
        metadata_calls += 1
        raise AssertionError("importlib.metadata.version must not run when .memory is absent")

    monkeypatch.setattr(memory, "digest_executing_code_tree", fail_code_tree)
    monkeypatch.setattr(code_files, "digest_executing_code_tree", fail_code_tree)
    monkeypatch.setattr(importlib.metadata, "version", fail_metadata)

    parsed = yamlio.parsed_yaml("alpha: 1\nbeta: [2, 3]\n", tmp_path)
    assert parsed == {"alpha": 1, "beta": [2, 3]}
    assert yamlio.parsed_yaml("alpha: 1\nbeta: [2, 3]\n", tmp_path) == parsed
    assert code_tree_calls == 0
    assert metadata_calls == 0


def test_stage1a_symlink_no_cache_code_mutation_and_lru_bound(
    tmp_path: Path, program: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Symlink .memory file is ignored without computing pin or loading poisoned data.
    forget()
    derived = tmp_path / "generated" / "derived-state"
    derived.mkdir(parents=True)
    outside = tmp_path / "outside.memory"
    outside.write_text("bad-head\nk\t1\n", encoding="utf-8")
    (derived / "parsed-yaml.memory").symlink_to(outside)
    mem = memory.remembered("parsed-yaml", tmp_path)
    assert not mem.knows("k")
    (derived / "parsed-yaml.memory").unlink()

    # 2. Existing .memory hits when code matches, invalidates on 1-byte yamlio.py mutation.
    forget()
    assert yamlio.parsed_yaml("x: 42\n", tmp_path) == {"x": 42}
    memory.keep(tmp_path)
    assert (derived / "parsed-yaml.memory").is_file()

    forget()
    warm = memory.remembered("parsed-yaml", tmp_path)
    key = memory.content_key("x: 42\n")
    assert warm.knows(key)

    yamlio_copy = program / "store" / "loading" / "yamlio.py"
    orig_text = yamlio_copy.read_text(encoding="utf-8")
    yamlio_copy.write_text(orig_text + "\n# mutated\n", encoding="utf-8")
    try:
        forget()
        code_files.digest_executing_code_tree.cache_clear()
        stale = memory.remembered("parsed-yaml", tmp_path)
        assert not stale.knows(key)
    finally:
        yamlio_copy.write_text(orig_text, encoding="utf-8")
        code_files.digest_executing_code_tree.cache_clear()

    # 3. LOS_NO_CACHE=1 bypasses both read and write.
    forget()
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    off = memory.remembered("parsed-yaml", tmp_path)
    assert not off.knows(key)
    off.put("new-key", {"v": 1})
    before_bytes = (derived / "parsed-yaml.memory").read_bytes()
    memory.keep(tmp_path)
    assert (derived / "parsed-yaml.memory").read_bytes() == before_bytes
    monkeypatch.delenv("LOS_NO_CACHE")

    # 4. In-memory _answers LRU stays bounded to 4,096 entries.
    bounded = Remembered("bounded", "pin")
    for i in range(memory._MAX_IN_MEMORY_ANSWERS + 128):
        bounded.put(f"k{i}", i)
    assert len(bounded._answers) == memory._MAX_IN_MEMORY_ANSWERS
    assert not bounded.knows("k0")
    assert bounded.knows(f"k{memory._MAX_IN_MEMORY_ANSWERS + 127}")

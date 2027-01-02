"""Tests for dynamic agent-program admission (Package 1.11)."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from uuid import uuid4

import pytest
from repo_builders import rich_fixture

from learning_os.adapters import agent_admission
from learning_os.adapters.agent_admission import ProofSpec
from learning_os.app.study_replies import render_line

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _fixed_macos(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(agent_admission, "macos_version", lambda: "15.0")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _program(tmp_path: Path, name: str = "standin", version: str = "codex-cli 9.9.9") -> Path:
    binary = tmp_path / name
    binary.write_text(
        f"#!/bin/sh\nif [ \"$1\" = --version ]; then\n  printf '%s\\n' {json.dumps(version)}\n  exit 0\nfi\nexit 1\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary


def _test_file(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _spec(
    tmp_path: Path,
    test_file: Path,
    *,
    company: str = "codex",
    tests: tuple[str, ...] | None = None,
    fence: Path | None = None,
    expected_tests: tuple[str, ...] | None = None,
) -> ProofSpec:
    if fence is None:
        fence = tmp_path / "fence.py"
        fence.write_text("FENCE = 1\n", encoding="utf-8")
    if expected_tests is None:
        expected_tests = tuple(re.findall(r"^def (test_\w+)\s*\(", test_file.read_text(encoding="utf-8"), re.M))
    return ProofSpec(
        company=company,
        program="Codex" if company == "codex" else company.capitalize(),
        binary_env="LEARNINGOS_CODEX_BIN" if company == "codex" else f"LEARNINGOS_{company.upper()}_BIN",
        tests=tests if tests is not None else (str(test_file),),
        fence_files=(str(fence),),
        expected_tests=expected_tests,
    )


def _pass_file(tmp_path: Path, name: str = "test_standin_pass.py") -> Path:
    return _test_file(
        tmp_path,
        name,
        "def test_one():\n    assert 1 + 1 == 2\n\ndef test_two():\n    assert True\n",
    )


def test_unknown_version_all_pass_is_admitted_and_rechecked_on_identity_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = _program(tmp_path)
    test_file = _pass_file(tmp_path)
    fence = tmp_path / "fence.py"
    fence.write_text("FENCE = 1\n", encoding="utf-8")
    spec = _spec(tmp_path, test_file, fence=fence)
    cache = agent_admission.admission_path()
    checks: list[int] = []

    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
        on_checking=lambda: checks.append(1),
    )
    assert outcome.admitted and outcome.checked and outcome.reason is None
    assert checks == [1]
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    # A matching entry answers the second message without another check.
    second = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
        on_checking=lambda: checks.append(1),
    )
    assert second.admitted and not second.checked and checks == [1]

    # Same version number, other program bytes -> checked again.
    binary.write_text(binary.read_text(encoding="utf-8") + "# other bytes\n", encoding="utf-8")
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
        on_checking=lambda: checks.append(2),
    )
    assert outcome.admitted and outcome.checked and checks[-1] == 2

    # Another macOS version changes the fence environment -> checked again.
    monkeypatch.setattr(agent_admission, "macos_version", lambda: "26.0")
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
        on_checking=lambda: checks.append(3),
    )
    assert outcome.admitted and outcome.checked and checks[-1] == 3

    # A changed test file -> checked again.
    test_file.write_text(test_file.read_text(encoding="utf-8") + "\n# changed test file\n", encoding="utf-8")
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert outcome.admitted and outcome.checked

    # A changed fence module invalidates the entry too -> checked again.
    fence.write_text("FENCE = 2\n", encoding="utf-8")
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert outcome.admitted and outcome.checked

    # Wrong rights count as missing and the next admission rewrites mode 0600.
    cache.chmod(0o644)
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert outcome.admitted and outcome.checked
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600

    # A file changed by hand fails its integrity check and counts as missing.
    text = cache.read_text(encoding="utf-8")
    cache.write_text(text.replace('"admitted_at": "', '"admitted_at": "x', 1), encoding="utf-8")
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert outcome.admitted and outcome.checked


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            "import pytest\n@pytest.mark.skip\ndef test_one(): pass\n"
            "@pytest.mark.skip\ndef test_two(): pass\n",
            "a protection test was skipped",
        ),
        (
            "import pytest\ndef test_one(): pass\n"
            "@pytest.mark.skip\ndef test_two(): pass\n",
            "a protection test was skipped",
        ),
        ("VALUE = 1\n", "no protection test ran"),
        ("def test_one(): pass\ndef test_two():\n    assert False\n", "a protection test failed"),
    ],
    ids=["all-skipped", "one-skipped", "none-collected", "one-fails"],
)
def test_proof_refusals_skip_empty_and_failure(
    tmp_path: Path, body: str, reason: str,
) -> None:
    binary = _program(tmp_path)
    test_file = _test_file(tmp_path, "test_standin_refusal.py", body)
    spec = _spec(tmp_path, test_file)
    cache = agent_admission.admission_path()
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert not outcome.admitted and outcome.checked and outcome.reason == reason
    assert not cache.exists()


def test_proof_timeout_is_refused(tmp_path: Path) -> None:
    binary = _program(tmp_path)
    test_file = _test_file(
        tmp_path, "test_standin_slow.py", "import time\ndef test_slow():\n    time.sleep(5)\n",
    )
    spec = _spec(tmp_path, test_file)
    cache = agent_admission.admission_path()
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
        timeout_s=0.4,
    )
    assert not outcome.admitted and outcome.checked
    assert "longer than two minutes" in str(outcome.reason)
    assert not cache.exists()


def test_codex_page_evidence_requires_the_strict_half_to_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = _program(tmp_path)
    # Normal proof passes; strict evidence run sets the env marker and this fails.
    strict_fail = _test_file(
        tmp_path,
        "test_standin_evidence_fail.py",
        "import os\ndef test_evidence():\n"
        "    assert os.environ.get('LOS_ADMIT_CODEX_EVIDENCE') != '1'\n",
    )
    fail_node = f"{strict_fail}::test_evidence"
    monkeypatch.setattr(agent_admission, "CODEX_EVIDENCE_NODE", fail_node)
    spec = _spec(tmp_path, strict_fail, tests=(fail_node,))
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert outcome.admitted and outcome.checked and outcome.codex_evidence is False
    assert not agent_admission.is_evidence_admitted(
        "codex", str(binary), "9.9.9", spec=spec,
    )

    strict_pass = _test_file(
        tmp_path,
        "test_standin_evidence_pass.py",
        "def test_evidence():\n    assert True\n",
    )
    pass_node = f"{strict_pass}::test_evidence"
    monkeypatch.setattr(agent_admission, "CODEX_EVIDENCE_NODE", pass_node)
    pass_spec = _spec(tmp_path, strict_pass, tests=(pass_node,))
    admitted = agent_admission.admit(
        "codex", str(binary), "9.9.8", root=REPO_ROOT, spec=pass_spec,
    )
    assert admitted.admitted and admitted.checked and admitted.codex_evidence is True
    assert agent_admission.is_evidence_admitted(
        "codex", str(binary), "9.9.8", spec=pass_spec,
    )


@pytest.mark.real_codex_version
def test_provider_environment_accepts_cached_admission_without_checking_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX shell stand-in required")
    import shutil

    if shutil.which("node") is None:
        pytest.skip("Codex environment needs node on PATH")
    from learning_os.adapters import obsidian_chat_provider as provider

    binary = _program(tmp_path, version="codex-cli 0.180.0")
    test_file = _pass_file(tmp_path)
    spec = _spec(tmp_path, test_file)
    monkeypatch.setitem(agent_admission.PROOFS, "codex", spec)

    with pytest.raises(provider.ProviderConfigError, match="not verified"):
        provider.codex_env(str(binary))
    outcome = agent_admission.admit("codex", str(binary), "0.180.0", root=REPO_ROOT)
    assert outcome.admitted and outcome.checked
    assert "HOME" in provider.codex_env(str(binary))

    def no_second_check(*_args: object, **_kwargs: object) -> tuple[bool, str]:
        pytest.fail("the cached admission should answer without running pytest")

    monkeypatch.setattr(agent_admission, "_run_pytest", no_second_check)
    second = agent_admission.admit("codex", str(binary), "0.180.0", root=REPO_ROOT)
    assert second.admitted and not second.checked
    assert "HOME" in provider.codex_env(str(binary))


def test_each_provider_fence_cannot_write_the_admission_cache(tmp_path: Path) -> None:
    cache = Path.home() / ".config/learningos/admitted-agents.json"
    cache_text = str(cache)
    from learning_os.adapters import obsidian_chat_provider as provider
    from learning_os.adapters import obsidian_chat_provider_claude as claude
    from learning_os.adapters import obsidian_chat_provider_gemini as gemini

    # Codex: phase-a filesystem entries are read/none only and never name the cache.
    argv = provider.codex_argv(
        "/fake/codex", tmp_path / "vault", None, tmp_path / "schema.json",
        config=provider.ProviderConfig("fixture", "low"),
    )
    filesystem = next(
        argv[index + 1].split("=", 1)[1]
        for index, token in enumerate(argv)
        if token == "-c" and argv[index + 1].startswith("permissions.phase-a.filesystem=")
    )
    assert cache_text not in filesystem
    assert ".config/learningos" not in filesystem
    assert '"read"' in filesystem and filesystem.count('"write"') == 1  # generated/

    # Claude: only generated/, private page cards and the per-turn scratch are writable; the cache lies outside every allowRead.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (tmp_path / "vault").mkdir(exist_ok=True)
    settings = claude.claude_settings(tmp_path / "vault", (), scratch)
    sandbox = settings["sandbox"]  # type: ignore[index]
    generated = str((tmp_path / "vault" / "generated").resolve())
    page_cards = str((tmp_path / "reading-memory" / "pages").resolve())
    assert sandbox["filesystem"]["allowWrite"] == [generated, page_cards, str(scratch.resolve())]
    assert all(not cache_text.startswith(str(Path(path).resolve())) for path in sandbox["filesystem"]["allowRead"])

    # Gemini: the typed read worker profile allows file writes only there too.
    profile = gemini.endpoint_profile(tmp_path / "vault", (), scratch)
    write_line = next(line for line in profile.splitlines() if "allow file-write*" in line)
    assert cache_text not in write_line
    assert ".config/learningos" not in write_line
    assert str(scratch.resolve()) in write_line
    # The main agy turn denies write_file/edit_file/command tools and outside-workspace access.
    gemini_settings = gemini.gemini_settings(scratch)
    assert gemini_settings["allowNonWorkspaceAccess"] is False
    assert "write_file(*)" in gemini_settings["permissions"]["deny"]


def test_message_without_open_view_prints_addon_line_once_a_day(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from learning_os.adapters import obsidian_chat
    from learning_os.adapters.obsidian_chat_core import ChatContext, ChatRequest

    rich_fixture(mini_repo)
    root = mini_repo.resolve()
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex/config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n', encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    def fake_turn(_root, _cmd, _env, _prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return 0, json.dumps({"answer_markdown": "Answer", "proposal": None})

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    nonce = "k" * 43
    context = ChatContext(root, None, None, None, None, None, False)
    first = ChatRequest(str(uuid4()), False, nonce, "Explain it.", context)
    assert obsidian_chat.handle_chat(root, first, lambda: "/fake/codex") == 0
    out = capsys.readouterr().out
    assert render_line("en", "add-on-updated") in out
    assert "Answer" in out

    capsys.readouterr()
    second = ChatRequest(str(uuid4()), False, nonce, "Explain it.", context)
    assert obsidian_chat.handle_chat(root, second, lambda: "/fake/codex") == 0
    out2 = capsys.readouterr().out
    assert render_line("en", "add-on-updated") not in out2
    assert "Answer" in out2

    # Next local day prints the line again.
    notice = state / "addon-updated.json"
    data = json.loads(notice.read_text(encoding="utf-8"))
    data["date"] = "2000-01-01"
    notice.write_text(json.dumps(data) + "\n", encoding="utf-8")
    third = ChatRequest(str(uuid4()), False, nonce, "Explain it.", context)
    assert obsidian_chat.handle_chat(root, third, lambda: "/fake/codex") == 0
    assert render_line("en", "add-on-updated") in capsys.readouterr().out


def test_production_proof_specs_match_the_step_table() -> None:
    codex = agent_admission.PROOFS["codex"]
    assert codex.tests == (
        "tests/test_obsidian_chat_security.py::test_d14_codex_sandbox_effect_denies_tmp_and_network_allows_roots",
        "tests/test_obsidian_chat_research.py::test_codex_sandbox_research_view_confinement",
        "tests/test_obsidian_chat_research.py::test_codex_sandbox_git_repo_and_semantic_fallback",
        "tests/test_obsidian_chat_evidence.py::test_runtime_witness_real_codex_launcher_and_collector",
    )
    assert codex.binary_env == "LEARNINGOS_CODEX_BIN"
    assert agent_admission.PROOFS["claude"].tests == ("tests/test_obsidian_chat_claude_sandbox.py",)
    assert agent_admission.PROOFS["gemini"].tests == ("tests/test_obsidian_chat_gemini_sandbox.py",)
    assert len(agent_admission.PROOFS["claude"].expected_tests) == 6
    assert len(agent_admission.PROOFS["gemini"].expected_tests) == 3
    assert len(codex.expected_tests) == 4
    for spec in agent_admission.PROOFS.values():
        for raw in (*spec.tests, *spec.fence_files):
            assert (REPO_ROOT / raw.split("::", 1)[0]).is_file(), raw
    assert agent_admission.CACHE_RELATIVE == Path(".config/learningos/admitted-agents.json")


def test_transitive_fence_dependency_change_invalidates_admission(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tools/learning_os").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[pytest]\n", encoding="utf-8")
    (root / "tests/conftest.py").write_text("", encoding="utf-8")
    shared = root / "tools/learning_os/shared_dep.py"
    shared.write_text("VALUE = 1\n", encoding="utf-8")
    fence = root / "tools/learning_os/fence.py"
    fence.write_text("from learning_os.shared_dep import VALUE\n", encoding="utf-8")
    test_file = root / "tests/test_proof.py"
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    binary = _program(tmp_path)
    spec = ProofSpec(
        company="codex",
        program="Codex",
        binary_env="LEARNINGOS_CODEX_BIN",
        tests=("tests/test_proof.py",),
        fence_files=("tools/learning_os/fence.py",),
        expected_tests=("test_ok",),
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=root, spec=spec,
    )
    assert outcome.admitted and outcome.checked
    assert agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", root=root, spec=spec,
    )
    # A transitive import of the fence module is part of the identity.
    shared.write_text("VALUE = 2\n", encoding="utf-8")
    assert not agent_admission.is_admitted(
        "codex", str(binary), "9.9.9", root=root, spec=spec,
    )
    checked = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=root, spec=spec,
    )
    assert checked.admitted and checked.checked


def test_identity_change_during_proof_refuses_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = _program(tmp_path)
    test_file = _test_file(
        tmp_path,
        "test_standin_mutates_binary.py",
        "import os, pathlib\n"
        "def test_mutates_binary():\n"
        "    path = pathlib.Path(os.environ['LEARNINGOS_CODEX_BIN'])\n"
        "    path.write_bytes(path.read_bytes() + b'# changed during check\\n')\n",
    )
    spec = _spec(tmp_path, test_file)
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert not outcome.admitted and outcome.checked
    assert outcome.reason == "the program or protection files changed during the check"
    assert not agent_admission.admission_path().exists()


@pytest.mark.real_codex_version
def test_handle_chat_admits_genuinely_unlisted_version_end_to_end(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import shutil

    if os.name == "nt" or shutil.which("node") is None:
        pytest.skip("Codex environment needs POSIX and node on PATH")
    from learning_os.adapters import obsidian_chat
    from learning_os.adapters.obsidian_chat_core import ChatContext, ChatRequest

    rich_fixture(mini_repo)
    root = mini_repo.resolve()
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex/config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n', encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    binary = _program(tmp_path, version="codex-cli 9.9.9")
    assert "9.9.9" not in agent_admission.PROOFS["codex"].expected_tests
    test_file = _pass_file(tmp_path)
    spec = _spec(tmp_path, test_file)
    monkeypatch.setitem(agent_admission.PROOFS, "codex", spec)
    proof_calls: list[int] = []
    original_run = agent_admission._run_pytest

    def counted_run(*args: object, **kwargs: object) -> tuple[bool, str]:
        proof_calls.append(1)
        return original_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(agent_admission, "_run_pytest", counted_run)

    def fake_turn(_root, _cmd, _env, _prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return 0, json.dumps({"answer_markdown": "Answer", "proposal": None})

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    nonce = "k" * 43
    context = ChatContext(root, None, None, None, None)
    first = ChatRequest(str(uuid4()), False, nonce, "Explain it.", context)
    assert obsidian_chat.handle_chat(root, first, lambda: str(binary)) == 0
    out = capsys.readouterr().out
    assert "Codex was updated to 9.9.9" in out
    assert "Answer" in out
    assert agent_admission.admission_path().is_file()
    assert proof_calls == [1]

    capsys.readouterr()
    second = ChatRequest(str(uuid4()), False, nonce, "Explain it.", context)
    assert obsidian_chat.handle_chat(root, second, lambda: str(binary)) == 0
    out2 = capsys.readouterr().out
    assert "Codex was updated to 9.9.9" not in out2
    assert "Answer" in out2
    assert proof_calls == [1]


def test_missing_expected_testcase_refuses_even_when_pytest_succeeds(
    tmp_path: Path,
) -> None:
    binary = _program(tmp_path)
    test_file = _test_file(tmp_path, "test_standin_incomplete.py", "def test_one():\n    assert True\n")
    spec = ProofSpec(
        company="codex",
        program="Codex",
        binary_env="LEARNINGOS_CODEX_BIN",
        tests=(str(test_file),),
        fence_files=(str(tmp_path / "fence.py"),),
        expected_tests=("test_one", "test_two"),
    )
    (tmp_path / "fence.py").write_text("FENCE = 1\n", encoding="utf-8")
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert not outcome.admitted and outcome.checked
    assert outcome.reason == "no protection test ran"


def test_pytest_addopts_does_not_change_proof_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k this_does_not_exist")
    binary = _program(tmp_path)
    test_file = _pass_file(tmp_path)
    spec = _spec(tmp_path, test_file)
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec,
    )
    assert outcome.admitted and outcome.checked


def test_protection_tests_use_unchecked_fence_bootstrap_and_candidate_binary() -> None:
    evidence = (REPO_ROOT / "tests/test_obsidian_chat_evidence.py").read_text(encoding="utf-8")
    assert "codex_env(" not in evidence
    assert "codex_fence_env(" in evidence
    claude = (REPO_ROOT / "tests/test_obsidian_chat_claude_sandbox.py").read_text(encoding="utf-8")
    assert "claude_fence_env(" in claude
    assert 'claude.CLAUDE_PROVIDER, "build_env"' in claude
    research = (REPO_ROOT / "tests/test_obsidian_chat_research.py").read_text(encoding="utf-8")
    assert 'shutil.which("codex")' not in research
    assert "obsidian_chat_provider.codex_binary()" in research


def test_missing_or_symlinked_required_dependency_refuses_admission(
    tmp_path: Path,
) -> None:
    binary = _program(tmp_path)
    pass_file = _pass_file(tmp_path)

    missing_fence = tmp_path / "missing-fence.py"
    spec_missing = ProofSpec(
        company="codex",
        program="Codex",
        binary_env="LEARNINGOS_CODEX_BIN",
        tests=(str(pass_file),),
        fence_files=(str(missing_fence),),
        expected_tests=("test_one", "test_two"),
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec_missing,
    )
    assert not outcome.admitted
    assert outcome.reason == "a required protection dependency is unavailable"

    link_fence = tmp_path / "linked-fence.py"
    link_fence.symlink_to(pass_file)
    spec_symlink = ProofSpec(
        company="codex",
        program="Codex",
        binary_env="LEARNINGOS_CODEX_BIN",
        tests=(str(pass_file),),
        fence_files=(str(link_fence),),
        expected_tests=("test_one", "test_two"),
    )
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec_symlink,
    )
    assert not outcome.admitted
    assert outcome.reason == "a required protection dependency is unavailable"

    link_test = tmp_path / "test_linked.py"
    link_test.symlink_to(pass_file)
    spec_linked_test = ProofSpec(
        company="codex",
        program="Codex",
        binary_env="LEARNINGOS_CODEX_BIN",
        tests=(str(link_test),),
        fence_files=(str(tmp_path / "fence.py"),),
        expected_tests=("test_one", "test_two"),
    )
    (tmp_path / "fence.py").write_text("FENCE = 1\n", encoding="utf-8")
    outcome = agent_admission.admit(
        "codex", str(binary), "9.9.9", root=REPO_ROOT, spec=spec_linked_test,
    )
    assert not outcome.admitted
    assert outcome.reason == "a required protection dependency is unavailable"

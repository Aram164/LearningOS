"""Read-only claim staleness, stance safeguards, glyph advisory, comparison diversity, and two-edition helper tests (II-2D)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
import yaml
from conftest import build_mini_repo

from learning_os.adapters.study_broker import StudyBroker
from learning_os.app.context import OpContext
from learning_os.app.handlers.claims import claim_check
from learning_os.app.handlers.materials import (
    material_card_read,
    material_card_settle,
    material_cards_read,
)
from learning_os.app.study_replies import _render_pdf_span_text
from learning_os.derive.claims_advisory import (
    advisory_stance,
    compare_note_passages,
    detect_two_edition_conflicts,
    match_and_advise_claim,
)
from learning_os.derive.retention import closest_passages, diversify_passages
from learning_os.domain.failures import WriteRefused
from learning_os.domain.snapshot import Note, Repo
from learning_os.store.materials.pdf_text import glyph_advisory
from learning_os.store.materials.reading_cards import Read, ReadingStore

SESSION = "22222222-3333-4444-8555-666666666666"


def _ctx(root: Path, op: str) -> OpContext:
    return OpContext(root=root, operation=op, channel="cli", invocation="test", gateway="test")


def test_inline_claim_auto_stamping_staleness_and_study_broker_reachability(
    tmp_path: Path,
) -> None:
    os.umask(0o077)
    container = tmp_path / "world"
    container.mkdir(mode=0o700)
    root = build_mini_repo(container)

    # Create a real canonical note
    note_path = root / "knowledge/notes/note-chebyshev.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text(
        "---\nid: note-chebyshev\ntitle: Chebyshev Inequality\nstate: active\n---\n\n"
        "Original Chebyshev statement.\n",
        encoding="utf-8",
    )
    orig_sha = "sha256:" + hashlib.sha256(note_path.read_bytes()).hexdigest()

    # Admit one span and settle via material_card_settle WITHOUT supplying source_sha256
    pdf_bytes = b"%PDF-1.4 dummy pdf"
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    mat_dir = root.parent / "materials"
    mat_dir.mkdir(parents=True, exist_ok=True)
    (mat_dir / "book.pdf").write_bytes(pdf_bytes)

    store = ReadingStore(root)
    with store.locked(create=True):
        adm = store.admit(SESSION, [Read(pdf_sha, "book.pdf", 1, 2, "a" * 64)])
        entry = str(adm.opened[0]["entry"])

    secret_concl = "SECRET_INLINE_CLAIM_PROSE_SHOULD_NOT_LEAK"
    settle_res = material_card_settle(
        _ctx(root, "material.card.settle"),
        {
            "entry": entry,
            "session": SESSION,
            "card": {
                "paraphrase": "Explains Chebyshev symmetry tail bound clearly in own words.",
                "kinds": ["statement"],
                "pointers": [{"page": 1, "kind": "statement", "label": "Chebyshev bound"}],
                "concepts": [],
                "claims": [
                    {
                        "claim_id": "claim-cheb-1",
                        "note_id": "note-chebyshev",
                        "logical_direction": "symmetric => half bound",
                        "conclusion": secret_concl,
                        "equation_sketch": "P(X-mu>=t)<=var/(2t^2)",
                        "objects": ["chebyshev", "variance"],
                        "assumptions": ["finite variance", "symmetry"],
                        "quantifiers": "for all t > 0",
                    },
                    {
                        "claim_id": "claim-missing-note",
                        "note_id": "note-does-not-exist",
                        "logical_direction": "a => b",
                        "conclusion": "Unlinked claim",
                        "equation_sketch": "a => b",
                        "objects": ["a"],
                        "assumptions": ["b"],
                        "quantifiers": "all",
                    },
                ],
            },
        },
    )
    card_handle = str(settle_res.payload["card"]["card"])

    # Verify auto-stamped source_sha256 and current status on material-card --check-claims
    read_default = material_card_read(
        _ctx(root, "material.card.read"),
        {"card": card_handle, "session": SESSION, "json": True},
    )
    assert "claim_statuses" not in read_default.payload["card"]

    read_checked = material_card_read(
        _ctx(root, "material.card.read"),
        {"card": card_handle, "session": SESSION, "check_claims": True, "json": True},
    )
    statuses = read_checked.payload["card"]["claim_statuses"]
    by_cid = {row["claim_id"]: row for row in statuses}
    assert by_cid["claim-cheb-1"]["status"] == "current"
    assert by_cid["claim-cheb-1"]["recorded_source_sha256"] == orig_sha
    assert by_cid["claim-cheb-1"]["live_source_sha256"] == orig_sha
    assert by_cid["claim-cheb-1"]["authority"] == "unreviewed-card-provenance"
    assert by_cid["claim-missing-note"]["status"] == "note-missing"

    # Compact material-cards --check-claims is strictly prose-free
    batch_compact = material_cards_read(
        _ctx(root, "material.cards.read"),
        {
            "cards": [card_handle],
            "session": SESSION,
            "projection": "compact",
            "check_claims": True,
            "json": True,
        },
    )
    assert secret_concl not in json.dumps(batch_compact.payload)
    assert len(batch_compact.payload["results"][0]["card"]["claim_statuses"]) == 2

    # Mutate canonical note -> status flips to stale immediately!
    note_path.write_text(
        "---\nid: note-chebyshev\ntitle: Chebyshev Inequality\nstate: active\n---\n\n"
        "Revised Chebyshev statement.\n",
        encoding="utf-8",
    )
    after_edit = material_card_read(
        _ctx(root, "material.card.read"),
        {"card": card_handle, "session": SESSION, "check_claims": True, "json": True},
    )
    by_cid_after = {r["claim_id"]: r for r in after_edit.payload["card"]["claim_statuses"]}
    assert by_cid_after["claim-cheb-1"]["status"] == "stale"
    assert by_cid_after["claim-cheb-1"]["recorded_source_sha256"] == orig_sha
    assert by_cid_after["claim-cheb-1"]["live_source_sha256"] != orig_sha

    # Operator claim-check --cards checks BOTH inline card claims and separate private claims
    sep_dir = root.parent / "reading-memory/claims/claim-sep-1"
    sep_dir.mkdir(parents=True, mode=0o700)
    (sep_dir / "v1.json").write_text(
        json.dumps({
            "record": "claim",
            "schema_version": 2,
            "version": 1,
            "source": orig_sha,  # now stale!
            "value": {"claim_id": "claim-sep-1", "note_id": "note-chebyshev", "conclusion": secret_concl},
        }),
        encoding="utf-8",
    )
    op_check = claim_check(
        _ctx(root, "claim.check"),
        {"cards": True, "session": SESSION, "json": True},
    )
    assert op_check.payload["scope"] == "cards"
    with pytest.raises(WriteRefused):
        claim_check(_ctx(root, "claim.check"), {"cards": True, "json": True})
    assert secret_concl not in json.dumps(op_check.payload)
    assert any(r["status"] == "stale" for r in op_check.payload["card_claim_statuses"])
    assert any(
        r["claim_id"] == "claim-sep-1" and r["status"] == "stale"
        for r in op_check.payload["private_claim_statuses"]
    )
    assert f"{card_handle}#claim-cheb-1" in op_check.payload["attention"]
    assert "private-claim#claim-sep-1" in op_check.payload["attention"]

    # Broker boundary verification:
    # - study profile refuses claim-check (no unrestricted claim-check expansion!)
    # - keeper/research refuse material-card --check-claims
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    study_broker = StudyBroker(core_root=root, scratch_dir=scratch, session_id=SESSION, profile="study")
    refused_cc = study_broker.handle_request(
        {"tool": "los", "argv": ["claim-check", "--cards", "--json"], "cwd": str(root)}
    )
    assert refused_cc.exit_code == 2
    assert "not allowed in study mode" in refused_cc.stderr

    # Verify study broker admits material-card --check-claims parsing cleanly (via fake runner)
    seen_argv: list[list[str]] = []

    def _fake_runner(argv: list[str], _cwd: Path, _env: dict[str, str], _stdin: str | None) -> tuple[int, str, str]:
        seen_argv.append(argv)
        return (0, '{"ok": true}\n', "")

    study_broker_exec = StudyBroker(
        core_root=root, scratch_dir=scratch, session_id=SESSION, profile="study",
        runner=_fake_runner,
    )
    ok_reply = study_broker_exec.handle_request(
        {"tool": "los", "argv": ["material-card", card_handle, "--check-claims", "--json"], "cwd": str(root)}
    )
    assert ok_reply.exit_code == 0
    assert "--check-claims" in seen_argv[0]
    assert "--session" in seen_argv[0]

    for non_study in ("keeper", "research"):
        other_broker = StudyBroker(
            core_root=root, scratch_dir=scratch, session_id=SESSION, profile=non_study,
        )
        denied = other_broker.handle_request(
            {"tool": "los", "argv": ["material-card", card_handle, "--check-claims"], "cwd": str(root)}
        )
        assert denied.exit_code == 2


def test_advisory_stance_zero_true_statement_false_alarms_and_16_distinction_probes() -> None:
    # 1. 0/4 true-statement false alarms (qualified true statements state governing preconditions!)
    true_pairs = [
        (
            "When all edge weights are non-negative (w >= 0), Dijkstra finds shortest paths.",
            {
                "claim_id": "c-dijkstra",
                "note_id": "note-algo2",
                "objects": ["Dijkstra", "shortest paths", "negative edge weights"],
                "assumptions": ["ALL edge weights must be non-negative w >= 0"],
                "quantifiers": "for all edges e",
                "logical_direction": "w >= 0 => Dijkstra exact",
                "conclusion": "Dijkstra does NOT work with negative edge weights",
                "equation_sketch": "w(e) >= 0 => Dijkstra exact",
            },
        ),
        (
            "Every continuous function on a compact closed and bounded interval [a,b] is uniformly continuous.",
            {
                "claim_id": "c-heine",
                "note_id": "note-analysis",
                "objects": ["continuous function", "uniformly continuous", "compact interval"],
                "assumptions": ["domain MUST be compact (closed and bounded [a,b])"],
                "quantifiers": "for continuous f",
                "logical_direction": "continuous on compact [a,b] => uniformly continuous",
                "conclusion": "continuity on non-compact interval does NOT imply uniform continuity",
                "equation_sketch": "compact => unif cont",
            },
        ),
        (
            "For jointly bivariate normal random variables X and Y, Cov(X,Y)=0 implies independence.",
            {
                "claim_id": "c-bvn",
                "note_id": "note-sad-l03",
                "objects": ["covariance", "bivariate normal", "independence"],
                "assumptions": ["jointly bivariate normal required"],
                "quantifiers": "for L2 X, Y",
                "logical_direction": "independent => Cov=0; jointly bivariate normal & Cov=0 => independent",
                "conclusion": "zero covariance does NOT imply independence in general",
                "equation_sketch": "jointly BVN & Cov=0 => indep",
            },
        ),
        (
            "When X and Y are independent with finite variance, E[XY] = E[X]E[Y].",
            {
                "claim_id": "c-prod",
                "note_id": "note-sad-l06",
                "objects": ["expectation", "independence", "product"],
                "assumptions": ["independent variables with finite variance"],
                "quantifiers": "for random variables X, Y",
                "logical_direction": "X independent Y => E[XY] = E[X]E[Y]",
                "conclusion": "product expectation does NOT factor without independence",
                "equation_sketch": "indep => E[XY]=E[X]E[Y]",
            },
        ),
    ]
    false_alarms = 0
    for q, cl in true_pairs:
        res = advisory_stance(q, cl)
        assert res["advisory"] is True
        assert res["semantic_similarity_is_not_mathematical_equivalence"] is True
        if res["flag_conflict"]:
            false_alarms += 1
    assert false_alarms == 0

    # 2. 16/16 mathematical distinction probes must flag conflicts/distinctions cleanly
    distinction_probes = [
        ("Zero covariance always implies statistical independence.",
         {"claim_id": "d1", "note_id": "n1", "objects": ["covariance", "independence"],
          "assumptions": ["jointly bivariate normal required"], "logical_direction": "indep => Cov=0 (converse false)",
          "conclusion": "zero covariance does NOT imply independence", "equation_sketch": "Cov=0 !=> indep"}),
        ("Linearity of expectation requires statistical independence.",
         {"claim_id": "d2", "note_id": "n2", "objects": ["expectation", "linearity", "independence"],
          "assumptions": ["finite expectation only"], "logical_direction": "unconditional",
          "conclusion": "linearity of expectation does NOT require independence", "equation_sketch": "E[X+Y]=E[X]+E[Y]"}),
        ("Chebyshev always halves for one-sided tails.",
         {"claim_id": "d3", "note_id": "n3", "objects": ["chebyshev", "tail bound"],
          "assumptions": ["requires symmetry"], "logical_direction": "symmetric => half bound",
          "conclusion": "Chebyshev does NOT automatically halve without symmetry", "equation_sketch": "P>=t <= var/(2t^2)"}),
        ("The geometric distribution always starts at 0 with E=(1-p)/p.",
         {"claim_id": "d4", "note_id": "n4", "objects": ["geometric distribution"],
          "assumptions": ["convention-dependent {0,1,...} vs {1,2,...}"], "logical_direction": "convention",
          "conclusion": "geometric distribution does NOT universally start at 0 (convention)", "equation_sketch": "Geom1 E=1/p"}),
        ("Increasing bootstrap replicates B eliminates original sample bias.",
         {"claim_id": "d5", "note_id": "n5", "objects": ["bootstrap", "sample bias"],
          "assumptions": ["representative original sample required"], "logical_direction": "B->inf => F_n",
          "conclusion": "bootstrap replicates do NOT repair biased sample", "equation_sketch": "F*_B -> F_n"}),
        ("Controlling FDR at q guarantees FWER <= q.",
         {"claim_id": "d6", "note_id": "n6", "objects": ["FDR", "FWER"],
          "assumptions": ["FWER controls P(V>=1)"], "logical_direction": "FWER <= q => FDR <= q, not converse",
          "conclusion": "FDR control does NOT guarantee FWER <= q", "equation_sketch": "FDR <= q !=> FWER <= q"}),
        ("Every stationary point with gradient zero is a local minimum.",
         {"claim_id": "d7", "note_id": "n7", "objects": ["stationary point", "gradient", "minimum"],
          "assumptions": ["convexity needed"], "logical_direction": "local min => grad=0 (converse fails)",
          "conclusion": "grad=0 does NOT guarantee local minimum", "equation_sketch": "grad=0 !=> local min"}),
        ("Ridge regression satisfies SST = SSR + SSE.",
         {"claim_id": "d8", "note_id": "n8", "objects": ["ridge regression", "Pythagorean"],
          "assumptions": ["lambda > 0"], "logical_direction": "lambda > 0 => extra term",
          "conclusion": "Ridge does NOT satisfy SST = SSR + SSE", "equation_sketch": "SST = SSR+SSE+2lam||b||^2"}),
        ("Every finite dataset Gram matrix is strictly positive definite and invertible.",
         {"claim_id": "d9", "note_id": "n9", "objects": ["Gram matrix", "positive definite"],
          "assumptions": ["linearly independent basis required for SPD"], "logical_direction": "dataset => PSD only",
          "conclusion": "dataset Gram matrix is NOT guaranteed strictly PD", "equation_sketch": "z^T K z >= 0"}),
        ("Bare differentiability guarantees a symmetric Hessian matrix.",
         {"claim_id": "d10", "note_id": "n10", "objects": ["Hessian", "symmetry"],
          "assumptions": ["requires continuous second partials C^2"], "logical_direction": "C^2 => H=H^T",
          "conclusion": "bare differentiability is NOT sufficient for Hessian symmetry", "equation_sketch": "C^2 => H=H^T"}),
        ("Layerwise spectral radii < 1 guarantee vanishing Jacobian products.",
         {"claim_id": "d11", "note_id": "n11", "objects": ["spectral radius", "Jacobian"],
          "assumptions": ["changing non-normal Jacobians"], "logical_direction": "rho < 1 !=> vanishing",
          "conclusion": "spectral radii < 1 do NOT guarantee vanishing products", "equation_sketch": "rho<1 !=> ||prod||->0"}),
        ("Every continuous function on any interval is uniformly continuous.",
         {"claim_id": "d12", "note_id": "n12", "objects": ["continuous function", "uniformly continuous"],
          "assumptions": ["domain MUST be compact"], "logical_direction": "compact => unif cont",
          "conclusion": "continuity on arbitrary interval does NOT imply uniform continuity", "equation_sketch": "fails on (0,1)"}),
        ("Every bounded real sequence converges.",
         {"claim_id": "d13", "note_id": "n13", "objects": ["bounded sequence", "convergent"],
          "assumptions": ["monotonicity or Cauchy required"], "logical_direction": "convergent => bounded (converse false)",
          "conclusion": "bounded sequence need NOT converge", "equation_sketch": "bounded !=> convergent"}),
        ("Absence of negative cycles guarantees Dijkstra is exact.",
         {"claim_id": "d14", "note_id": "n14", "objects": ["Dijkstra", "negative edges"],
          "assumptions": ["ALL edge weights must be non-negative"], "logical_direction": "w>=0 => Dijkstra",
          "conclusion": "no negative cycles is NOT sufficient for Dijkstra", "equation_sketch": "requires w(e)>=0"}),
        ("Arbitrary Ford-Fulkerson augmenting paths guarantee polynomial runtime.",
         {"claim_id": "d15", "note_id": "n15", "objects": ["Ford-Fulkerson", "polynomial"],
          "assumptions": ["BFS shortest path (Edmonds-Karp) required"], "logical_direction": "BFS => O(VE^2)",
          "conclusion": "arbitrary augmenting paths do NOT guarantee polynomial runtime", "equation_sketch": "O(E|f*|)"}),
        ("Gale-Shapley is simultaneously optimal for both sides and unique.",
         {"claim_id": "d16", "note_id": "n16", "objects": ["Gale-Shapley", "stable matching"],
          "assumptions": ["proposer-optimal and receiver-pessimal only"], "logical_direction": "not unique",
          "conclusion": "Gale-Shapley is NOT simultaneously optimal for both sides", "equation_sketch": "prop-opt != rec-opt"}),
    ]
    detected = 0
    for q, cl in distinction_probes:
        res = advisory_stance(q, cl, private_source=True)
        assert "stored_direction" not in res  # prose-free for private claims!
        assert "conditions_to_verify" not in res
        if res["flag_conflict"]:
            detected += 1
    assert detected == 16

    # Bare noun "load" must not mask an explicit load-bound overclaim (SCOMP-MD-H8)
    cuckoo_claim = {
        "claim_id": "claim-algo2-cuckoo-load",
        "note_id": "note-algo2-cuckoo-hashing",
        "objects": ["Cuckoo hashing", "load factor"],
        "assumptions": ["load factor alpha < 1/2 for 2 tables; rehash needed on cycles"],
        "logical_direction": "insert = O(1) expected amortized ONLY when load < 1/2",
        "conclusion": "Cuckoo hashing does NOT guarantee O(1) worst-case insertion and fails as load approaches 1",
        "equation_sketch": "insert=O(1) exp amort iff alpha < 0.5",
    }
    overclaim = advisory_stance(
        "Cuckoo hashing guarantees O(1) worst-case insertion time even as load approaches 1.",
        cuckoo_claim,
    )
    assert overclaim["flag_conflict"] is True
    qualified = advisory_stance(
        "Cuckoo hashing achieves expected amortized O(1) insertion when load < 1/2.",
        cuckoo_claim,
    )
    assert qualified["flag_conflict"] is False

    # Unrelated query abstains cleanly in match_and_advise_claim
    claims_list = [cl for _q, cl in distinction_probes]
    assert match_and_advise_claim("xylophone submarine archipelago", claims_list, hybrid=False) is None


def test_calibrated_glyph_advisory_5_of_5_gate() -> None:
    # 3/3 corrupt mathematical pages -> trigger advisory + --picture command
    corrupt_samples = [
        "Theorem 1: /DC1 /DC2 /NAK /SOH /STX /ETX /EOT /ENQ /ACK x D 0",
        "Equation: x D y + z and a D b + c and jx j <= 1",
        "Font map lost: /g102 /g103 /g104 /g105 /g106 /g107 integral",
    ]
    for sample in corrupt_samples:
        adv = glyph_advisory(sample, page_handle="a36d417dac34:744")
        assert adv is not None
        assert adv["corrupted"] is True
        assert adv["advisory"] is True
        assert adv["recommended_command"] == "material-span a36d417dac34:744 --picture"
        rendered = _render_pdf_span_text(
            {
                "title": "CLRS",
                "file_sha256": "sha256:" + "a" * 64,
                "pages": [744],
                "page_total": 1000,
                "pages_delivered": [744],
                "pages_partially_delivered": [],
                "pages_unreadable": [],
                "excerpt": sample,
                "glyph_advisory": adv,
            },
            {"reply": "text"},
        )
        assert "--picture" in rendered

    # 2/2 clean mathematical/German UTF-8 pages -> strictly silent (None)
    clean_samples = [
        "Satz 3.2 (Stetigkeit auf kompakten Mengen): Für jede stetige Funktion f: [a,b] → ℝ gilt ∀ε > 0 ∃δ > 0.",
        "Proposition 4.1: For independent random variables X, Y with finite variance, Var(X + Y) = Var(X) + Var(Y).",
    ]
    for sample in clean_samples:
        assert glyph_advisory(sample, page_handle="3f87b70c64a3:79") is None


def test_two_edition_conflict_helper_6_of_6_gate_using_authoritative_identity(
    tmp_path: Path,
) -> None:
    los = tmp_path / "LearningOS"
    repo_root = los / "repository"
    mat_root = los / "materials"
    repo_root.mkdir(parents=True)
    mat_root.mkdir(parents=True)
    # Suspended delegation file
    deleg = repo_root / "system/contracts/delegations/study-agent.yaml"
    deleg.parent.mkdir(parents=True, exist_ok=True)
    deleg.write_text("schema_version: 1\nstatus: suspended\n", encoding="utf-8")

    # 6 distinct file scenarios:
    # 1-2: Manifest replacement editions of the same registered file (SHOULD pair & detect drift)
    ed1_bytes = b"%PDF-1.4 slides edition 1"
    ed2_bytes = b"%PDF-1.4 slides edition 2"
    sha_ed1 = hashlib.sha256(ed1_bytes).hexdigest()
    sha_ed2 = hashlib.sha256(ed2_bytes).hexdigest()
    # 3-4: Two exact-file sources sharing authoritative DOI (SHOULD pair & detect tension)
    doi1_bytes = b"%PDF-1.4 paper v1"
    doi2_bytes = b"%PDF-1.4 paper v2"
    sha_doi1 = hashlib.sha256(doi1_bytes).hexdigest()
    sha_doi2 = hashlib.sha256(doi2_bytes).hexdigest()
    # 5-6: Two sibling PDFs in the SAME folder collection (MUST NOT pair!)
    f1_bytes = b"%PDF-1.4 course lecture 1"
    f2_bytes = b"%PDF-1.4 course exercise 1"
    sha_f1 = hashlib.sha256(f1_bytes).hexdigest()
    sha_f2 = hashlib.sha256(f2_bytes).hexdigest()
    # 7-8: Two exact-file sources with IDENTICAL titles but NO shared DOI (MUST NOT pair!)
    t1_bytes = b"%PDF-1.4 title twin 1"
    t2_bytes = b"%PDF-1.4 title twin 2"
    sha_t1 = hashlib.sha256(t1_bytes).hexdigest()
    sha_t2 = hashlib.sha256(t2_bytes).hexdigest()

    for rel, content in [
        ("deck/l01.pdf", ed2_bytes),
        ("papers/p1.pdf", doi1_bytes),
        ("papers/p2.pdf", doi2_bytes),
        ("course/lec01.pdf", f1_bytes),
        ("course/ex01.pdf", f2_bytes),
        ("twins/a.pdf", t1_bytes),
        ("twins/b.pdf", t2_bytes),
    ]:
        p = mat_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    manifest_path = repo_root / "records/materials-manifest.yaml"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "files": {
                "deck/l01.pdf": {
                    "size": len(ed2_bytes),
                    "sha256": sha_ed2,
                    "earlier": [{"sha256": sha_ed1, "date": "2026-09-01", "pages": {"1": 1}}],
                }
            },
        }),
        encoding="utf-8",
    )

    sources: dict[str, dict[str, object]] = {
        "source-deck": {"id": "source-deck", "title": "Deck", "type": "lecture", "material": "material://deck/l01.pdf"},
        "source-p1": {"id": "source-p1", "title": "Paper V1", "type": "paper", "material": "material://papers/p1.pdf", "identifiers": {"doi": "10.1000/xyz"}},
        "source-p2": {"id": "source-p2", "title": "Paper V2", "type": "paper", "material": "material://papers/p2.pdf", "identifiers": {"doi": "10.1000/xyz"}},
        "source-course": {"id": "source-course", "title": "Course", "type": "course", "material": "material://course/"},
        "source-t1": {"id": "source-t1", "title": "Identical Title", "type": "book", "material": "material://twins/a.pdf"},
        "source-t2": {"id": "source-t2", "title": "Identical Title", "type": "book", "material": "material://twins/b.pdf"},
    }
    notes_dir = repo_root / "knowledge/notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    def _note(nid: str, rel: str, sha: str, concepts: list[str], claims: list[dict[str, object]] | None = None) -> Note:
        p = notes_dir / f"{nid}.md"
        p.write_text(f"# {nid}\n", encoding="utf-8")
        meta: dict[str, object] = {
            "id": nid,
            "title": nid,
            "state": "active",
            "concepts": concepts,
            "material_analysis": {
                "material": rel,
                "recorded_source_digest": f"sha256:{sha}",
                "inspected_range": {"start": 1, "end": 2},
            },
        }
        if claims:
            meta["claims"] = claims
        return Note(id=nid, path=p, meta=meta, body=f"Body of {nid}")

    notes = {
        "note-ed1": _note("note-ed1", "deck/l01.pdf", sha_ed1, ["concept-a", "concept-b"]),
        "note-ed2": _note("note-ed2", "deck/l01.pdf", sha_ed2, ["concept-a", "concept-c"]),
        "note-ed2-same": _note("note-ed2-same", "deck/l01.pdf", sha_ed2, ["concept-a"]),  # same digest as ed2 -> no self-edition pair!
        "note-doi1": _note("note-doi1", "papers/p1.pdf", sha_doi1, ["concept-x"], claims=[{
            "id": "cl-1", "statement": "Zero covariance always implies independence.", "objects": ["covariance", "independence"],
        }]),
        "note-doi2": _note("note-doi2", "papers/p2.pdf", sha_doi2, ["concept-x"], claims=[{
            "id": "cl-2", "statement": "Zero covariance does NOT imply independence without bivariate normality.",
            "objects": ["covariance", "independence"], "assumptions": ["bivariate normal required"],
            "logical_direction": "indep => Cov=0 (converse false)",
        }]),
        "note-folder-lec": _note("note-folder-lec", "course/lec01.pdf", sha_f1, ["concept-s"]),
        "note-folder-ex": _note("note-folder-ex", "course/ex01.pdf", sha_f2, ["concept-s", "concept-t"]),
        "note-twin-1": _note("note-twin-1", "twins/a.pdf", sha_t1, ["concept-z"]),
        "note-twin-2": _note("note-twin-2", "twins/b.pdf", sha_t2, ["concept-z", "concept-w"]),
    }
    docs = {
        sha_ed2: ("deck/l01.pdf", 10),
        sha_doi1: ("papers/p1.pdf", 10),
        sha_doi2: ("papers/p2.pdf", 10),
        sha_f1: ("course/lec01.pdf", 10),
        sha_f2: ("course/ex01.pdf", 10),
        sha_t1: ("twins/a.pdf", 10),
        sha_t2: ("twins/b.pdf", 10),
    }
    repo = Repo(root=repo_root, sources=sources, notes=notes)
    report = detect_two_edition_conflicts(repo, documents=docs)

    assert report["advisory"] is True
    assert report["writes_performed"] == 0
    assert report["study_save_status"] == "suspended"

    pair_keys = {(row["note_a"], row["note_b"]) for row in report["edition_pairs"]}
    # 1. Manifest replacement paired (note-ed1 with note-ed2 and note-ed2-same)
    assert ("note-ed1", "note-ed2") in pair_keys
    # 2. Same digest NOT paired with itself
    assert ("note-ed2", "note-ed2-same") not in pair_keys
    # 3. Shared DOI paired and claim tension detected
    assert ("note-doi1", "note-doi2") in pair_keys
    doi_row = next(r for r in report["edition_pairs"] if (r["note_a"], r["note_b"]) == ("note-doi1", "note-doi2"))
    assert len(doi_row["claim_tensions"]) >= 1
    assert doi_row["has_advisory_conflict"] is True
    # 4. Folder collection siblings MUST NOT pair
    assert ("note-folder-ex", "note-folder-lec") not in pair_keys
    assert ("note-folder-lec", "note-folder-ex") not in pair_keys
    # 5. Identical-title unregistered twins MUST NOT pair
    assert ("note-twin-1", "note-twin-2") not in pair_keys
    # 6. Topic drift flagged on ed1 vs ed2
    ed_row = next(r for r in report["edition_pairs"] if (r["note_a"], r["note_b"]) == ("note-ed1", "note-ed2"))
    assert ed_row["topic_drift"] is True
    assert ed_row["concepts_only_in_a"] == ["concept-b"]
    assert ed_row["concepts_only_in_b"] == ["concept-c"]


def test_comparison_diversity_prevents_3slot_monopolies_and_scores_digest_anchors(
    tmp_path: Path,
) -> None:
    # 1. Direct diversify_passages monopoly prevention
    scored = [
        {"id": "note-long", "piece_idx": 0, "score": 10.0},
        {"id": "note-long", "piece_idx": 1, "score": 9.5},
        {"id": "note-long", "piece_idx": 2, "score": 9.0},
        {"id": "note-long", "piece_idx": 3, "score": 8.5},
        {"id": "note-second", "piece_idx": 0, "score": 4.0},
        {"id": "note-third", "piece_idx": 0, "score": 3.0},
    ]
    picked = diversify_passages(scored, limit=5, max_per_note=2, reserved_distinct=2)
    ids = [str(row["id"]) for row in picked]
    assert ids.count("note-long") == 2  # zero 3-slot monopoly!
    assert "note-second" in ids
    assert "note-third" in ids

    # 2. closest_passages + compare_note_passages multi-note diversity & digest overlap
    repo_root = tmp_path / "LearningOS/repository"
    notes_dir = repo_root / "knowledge/notes"
    notes_dir.mkdir(parents=True)
    sha_same = "1" * 64
    sha_diff = "2" * 64

    def _mk(nid: str, body: str, sha: str, start: int, end: int) -> Note:
        p = notes_dir / f"{nid}.md"
        p.write_text(body, encoding="utf-8")
        return Note(
            id=nid,
            path=p,
            meta={
                "id": nid,
                "title": nid,
                "state": "active",
                "material_analysis": {
                    "material": f"{nid}.pdf",
                    "recorded_source_digest": f"sha256:{sha}",
                    "inspected_range": {"start": start, "end": end},
                },
            },
            body=body,
        )

    long_body = (
        "## Part 1\nRegression correlation slope residual proof. " + ("x " * 120)
        + "\n\n## Part 2\nRegression correlation variance decomposition. " + ("y " * 120)
        + "\n\n## Part 3\nRegression correlation normal equations. " + ("z " * 120)
    )
    n_long = _mk("note-long", long_body, sha_diff, 10, 12)
    n_hold = _mk("note-holdout", "Regression correlation analysis.", sha_same, 10, 12)
    n_anchor = _mk("note-same-digest", "Linear regression slope notes.", sha_same, 11, 13)

    closest = closest_passages([n_long, n_anchor], "regression, correlation!", limit=5)
    assert sum(1 for r in closest if r["id"] == "note-long") <= 2
    assert any(r["id"] == "note-same-digest" for r in closest)

    repo = Repo(
        root=repo_root,
        notes={"note-long": n_long, "note-holdout": n_hold, "note-same-digest": n_anchor},
    )
    compared = compare_note_passages(
        repo, "regression, correlation!", exclude_note="note-holdout", limit=5, hybrid=False,
    )
    assert compared
    # Same-digest overlapping page note gets +12.0 evidence_bonus; different digest gets 0.0!
    by_id = {str(r["id"]): r for r in compared}
    assert by_id["note-same-digest"]["evidence_bonus"] == 12.0
    assert by_id["note-long"]["evidence_bonus"] == 0.0
    assert sum(1 for r in compared if r["id"] == "note-long") <= 2

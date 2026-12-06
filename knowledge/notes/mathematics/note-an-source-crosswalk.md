---
id: note-an-source-crosswalk
type: note
title: Analysis (AN) — Source Crosswalk (narrative & layer model)
created: '2026-07-02'
role: crosswalk
state: evolving
authorship: mixed
concepts:
- concept-real-numbers
- concept-sequences-convergence
- concept-series
- concept-limits-continuity
- concept-uniform-convergence
- concept-differentiation
- concept-taylor-series
- concept-riemann-integral
- concept-proof-technique
sources:
- source-analysis-skript
- source-abbott-understanding-analysis
- source-grieser-analysis1
- source-lebl-basic-analysis
- source-forster-wessoly
- source-fritzsche-trainingsbuch
- source-deitmar-uebungsbuch
- source-ableitinger-musterloesungen
- source-mit-18100a
- source-professor-leonard
- source-3b1b-essence-of-calculus
- source-analysis-klausuren-extern
- source-strang-calculus
contexts:
- workspace-m2-exam-prep
---

> **Migration note (2026-07-17, Stage 2):** decomposed from
> `Plans/Math/analysis/AN_Source-Crosswalk.md` (legacy tree, created KW 27;
> 5-PDF triage Jul 4). The per-block shelf/selector judgments live canonically
> as evaluations on the source records; the per-block skript page ranges and
> session sequencing remain in the legacy Chat8 plan (operational — see
> `work/active/workspace-m2-exam-prep/`). This note keeps the layer model and
> the rules.

# Analysis source crosswalk (narrative)

Keyed to **the skript** (`unser skript.pdf`, 258 pp) — THE exam-defining source;
everything else exists to make the skript readable and its proofs reproducible.

## The layer model

**Layer 1 — intuition/calc fluency** (Professor Leonard, 3B1B Essence of
Calculus, Strang, Thomas): watch/read BEFORE the skript when a topic is new —
never as a substitute. **Layer 2 — the skript** ⭐: definitions, theorem
statements, notation; the Klausur comes from here. **Layer 3 — rigor/proof
technique** (MIT 18.100A mapped lectures, Abbott, Grieser as the DE Abbott,
Lebl, Ross, Rudin for the hardest proofs only): watch mapped lectures only,
never linearly; pick ONE book per stuck proof. **DE quick-help** (Daniel Jung,
MathePeter): 5-minute unblocks for German terms/techniques, not systematic
study. **Drill** (Forster-Wessoly ⭐, Fritzsche as the gentlest tier, Deitmar
for fresh problems, the Drill-Lösungen folder): the exam points live here.

## Rules that made this work

The gentle→rigorous ladder means: when a proof stalls, drop a layer, don't
grind. `kleine_beweise.pdf` (the HU tutors' short-proof practice shortlist) mirrors exam style (per its own p. 1 disclaimer, student tutors have no knowledge of actual exam contents — treat it as practice guidance, not a syllabus guarantee), and
Ableitinger/Herrmann teaches exactly the skill of reading and reproducing such
Musterlösungen. Rodriguez's xⁿ-on-[0,1] counterexample (18.100A L23–L24) is the
exam's favorite uniform-convergence trap. The external Klausur bank went fully
local on Jul 2 (link-rot risk closed); Ulm has no solutions — use it as the
timed mock.

## The Jul-4 triage story (provenance of the shelf)

Five unidentified PDFs were triaged from title pages + TOCs: `Analysis(1)
sehrgut` = **Grieser**; `Trainingsbuch` = **Fritzsche** ⭐; `Übungsbuch zur
Analysis` = **Deitmar**; `AnalysisAufgabenMItLösungen` = **Ableitinger/
Herrmann**; `Analysis Kapitel 2` = a 49-pp excerpt of the course skript
(Stand Okt 2024) — redundant with the full skript pp. 11–50, kept only as a
lightweight AN.0 phone copy. Their per-block slots are on the source records.


## Update (2026-12-06): HU Proof Dependency Spine & Scope Boundaries

- **Canonical theorem/proof spine:** See `note-hu-analysis-theorem-proof-spine` for the full bottom-up Ch. 2–7 derivation chain (`unser skript.pdf` `PDF = printed + 10`) paired with Abbott (`abbott.pdf`).
- **Official MVT $\to$ Rolle dependency order:** In `unser skript.pdf` (PDF pp. 155–156), `Satz 6.12` (Mean Value Theorem) is proved first via secant deviation + EVT (`Satz 5.28`) + interior extremum (`Lemma 6.11`), and `Korollar 6.13` (Rolle) follows as its corollary (`kleine_beweise.pdf` p. 2 explicitly prescribes proving `6.13` from `6.12`). Abbott §5.3 proves Rolle before MVT.
- **`ana_inf_serieWV.pdf` scope boundary:** Exam-paced practice tasks (`WV1.1–WV1.4`) cover Chapters 1 through §5.5 only.

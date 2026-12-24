---
id: note-hu-analysis-theorem-proof-spine
type: note
role: synthesis
title: HU Analysis — Theorem and Proof Dependency Spine
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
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
contexts:
- workspace-m2-exam-prep
---

# HU Analysis — Theorem and Proof Dependency Spine

- **Shows:** The HU Analysis theorem and proof dependency spine: completeness, sequences and series, continuity, compactness, differentiation and integration.
- **Needs:** school-level analysis notation and willingness to follow definitions and proofs.
- **Leaves out:** worked exercise solutions beyond the cited practice sheets; Abbott-first and HU sequences are kept distinct.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis** (`note-hu-analysis-theorem-proof-spine`, `role: synthesis`, workspace `workspace-m2-exam-prep`).  
> **Primary sources:** `source-analysis-skript` (`unser skript.pdf` Stand 04.02.2025, physical `PDF = printed + 10`; `kleine_beweise.pdf`; `ana_inf_serie06.pdf`; `Pd3szO-ana_inf_serie08.pdf`; `ana_inf_serieWV.pdf`) paired with `source-abbott-understanding-analysis` (`abbott.pdf`, chapter-varying offsets: Ch. 1 `+13`, Ch. 2 `+12`, Ch. 5 `+11`, Ch. 6 `+10`, Ch. 7 `+9`). Cross-links `note-an-source-crosswalk` and `note-math-foundations-consolidation-exercise-bank`.

This synthesis builds the Humboldt-Universität zu Berlin Mathematik 2 (`Analysis und ihre Bezüge zur Informatik`) theorem and proof spine bottom-up, separating official examination sequence and scope from supplementary textbook proofs.

---

## 1. Course-Sequence Resolution: HU MVT-First vs. Abbott Rolle-First

> [!IMPORTANT]
> **Checkpoint queue correction:** An early Reader Campaign II proof queue suggested *"Derive the mean value theorem from Rolle"* for HU revision. Physical inspection of `unser skript.pdf` (PDF pp. 155–156) and `kleine_beweise.pdf` (PDF p. 2) confirms the **official HU script uses the opposite dependency order**. Prioritize the HU chain for exam reproduction while retaining Abbott's Rolle-first chain for cross-checking.

| Proof step | Official HU Script (`unser skript.pdf`, PDF pp. 155–156) | Abbott (`abbott.pdf`, §5.3, PDF pp. 167–168) |
|---|---|---|
| 1. Extreme values | `Satz 5.28` (EVT on $[a,b]$) + `Lemma 6.11` (interior extremum $\implies f'(x_0)=0$) | `Thm. 4.4.2` (EVT) + `Thm. 5.2.6` (Interior Extremum) |
| 2. First theorem | **`Satz 6.12` (Mean Value Theorem)** proved directly via secant deviation $h(x)=f(x)-\ell(x)$ ($h(a)=h(b)=0$); if $h \not\equiv 0$, EVT attains a nonzero extremum on $(a,b)$ where $h'(x_0)=0$ | **`Thm. 5.3.1` (Rolle's Theorem)** proved directly assuming $f(a)=f(b)$ via EVT + Interior Extremum |
| 3. Corollary | **`Korollar 6.13` (Satz von Rolle):** *"Folgt direkt aus Satz 6.12, da $\frac{f(b)-f(a)}{b-a}=0$."* | **`Thm. 5.3.2` (Mean Value Theorem)** proved by reducing $d(x)=f(x)-\text{secant}(x)$ to Rolle |
| Exam drill note | `kleine_beweise.pdf` p. 2 explicitly prescribes: *"Korollar 6.13 explizit mittels 6.12 (Satz von Rolle)"* | `Cor. 5.3.3` follows immediately ($g'=0$ on interval $\implies g$ constant), matching HU `Korollar 6.14` |

### Scope and Practice-Sheet Authority Boundaries

- **`kleine_beweise.pdf` disclaimer (PDF p. 1, verbatim sense):** *"Beachtet bitte: Diese Aufstellung wurde von uns studentischen Hilfskräften zusammengetragen und steht in keinem uns bekannten Zusammenhang mit den Inhalten der Klausur."* Treat it as a structured tutor shortlist for understanding core short proofs, **never** as guaranteed exam coverage.
- **`ana_inf_serieWV.pdf` (PDF p. 1):** Explicitly scopes its four 30–45 minute exam-paced tasks (`WV1.1–WV1.4`) to **Chapters 1 through §5.5** (ending at compactness/EVT/Heine–Cantor; excluding §§5.7, 6, 7).

---

## 2. Completeness, Suprema, Archimedean Property, and $\mathbb{Q}$-Density (Ch. 2 / Abbott §§1.3–1.4)

1. **Supremum vs. maximum (`unser skript.pdf` PDF pp. 25–28; `abbott.pdf` PDF pp. 29–32):**
   - `Def. 2.8, 2.10, 2.15`: $\sup M = \max M$ iff the least upper bound belongs to $M$ (e.g., $M=\{1-1/n:n\in\mathbb{N}\}$ or $(0,2)$ has $\sup=1$ / $2$ with no maximum).
   - **$\varepsilon$-characterization (`Abbott Lemma 1.3.8`, PDF p. 31):** An upper bound $s$ of $A \neq \emptyset$ equals $\sup A$ iff $\forall \varepsilon > 0,\,\exists a \in A$ with $s - \varepsilon < a$.
2. **Completeness Axiom `(V)` and the $\mathbb{Q}$-gap (`unser skript.pdf` `Bem. 2.11, 2.13`, PDF pp. 26–27; `Abbott Ex. 1.3.6`, PDF p. 30):**
   - $M=\{x\in\mathbb{Q}: x^2<2\}$ is nonempty and bounded above in $\mathbb{Q}$ (e.g., by $2$), yet has no supremum in $\mathbb{Q}$: assuming $\sup_{\mathbb{Q}} M = s = p/q$ ($\gcd(p,q)=1$) leads to $s^2=2 \implies p^2=2q^2$, forcing both $p$ and $q$ even (or Abbott's direct constructive proof that every rational upper bound can be lowered while staying rational).
3. **Consequences of Completeness (`unser skript.pdf` PDF pp. 28–30):**
   - Uniqueness of `sup`/`inf` (`Lemma 2.14`) $\implies$ **Archimedean property (`Satz 2.16`):** $\mathbb{N}$ is unbounded in $\mathbb{R}$ (proved indirectly by taking $s=\sup\mathbb{N}$, giving $n_0 > s-1 \implies n_0+1 > s$) $\implies$ **Eudoxus (`Satz 2.17`):** $\forall x>0\,\exists n\in\mathbb{N}: 0 < \frac{1}{n} < x$ $\implies$ **Density of $\mathbb{Q}$ (`Satz 2.21`)**.
   - Computational caveat (`Ex. 2.20`, PDF p. 30): mathematical floor $\lfloor x \rfloor$ rounds toward $-\infty$, whereas Python `int(-2.7)` truncates toward $0$ (`-2`) while `-2.7 // 1` matches floor (`-3`).
   - Completeness nuance (`Abbott pp. 79–82`): In general ordered fields, neither the Nested Interval Property nor the Cauchy Criterion recovers the Least Upper Bound Property without additionally assuming the Archimedean property.

---

## 3. Sequences, Cauchy Criterion, and Infinite Series (Ch. 3–4 / Abbott §§2.2–2.7)

### Sequences and Cauchy Proof Structure (`unser skript.pdf` PDF pp. 65–66, 77–78; `Abbott` PDF pp. 79–82, `Serie 06`, `WV1.1`)

- **Quantifier negation (`Def. 3.19–3.20`):** $a_n \to a$ requires $\forall\varepsilon>0\,\exists n_0\in\mathbb{N}\,\forall n\ge n_0: |a_n-a|<\varepsilon$. Convergent sequences have unique limits and are bounded (`Lemma 3.21`).
- **Cauchy Criterion (`Satz 3.43`, PDF p. 78):** Every real Cauchy sequence converges:
  1. Choose $\varepsilon=1$ to bound the tail $|x_n| \le |x_{n_0}| + 1$, plus the finite prefix $\{x_0,\dots,x_{n_0-1}\}$ (`Lemma 3.42`, 0-indexed in HU).
  2. By Bolzano–Weierstrass (`§3.5`, PDF p. 77), obtain an accumulation point $x$ (or convergent subsequence $x_{n_k}\to x$ via `Satz 3.40` / `Abbott §2.6`).
  3. Triangle-inequality split (`\varepsilon/2`): pick $N_1$ for Cauchy $|x_n - x_m| < \varepsilon/2$ and a late index $m \ge N_1$ with $|x_m - x| < \varepsilon/2$.
  - **HU proof-reading note (`Satz 3.43` PDF p. 78):** HU jumps directly from "bounded $\implies$ has an accumulation point $x$" to $|x_{n_0}-x|<\varepsilon/2$ without writing an explicit subsequence notation $(x_{n_k})$; both are equivalent via `Lemma 3.35`, and writing the explicit $m$ makes the proof airtight.
  - **Counterexample (`Abbott Ex. 2.6.5`, PDF p. 82):** Small adjacent steps ($|s_{n+1}-s_n| \to 0$) do **not** imply Cauchy: harmonic partial sums $H_n = \sum_{k=1}^n 1/k$ have increments $1/(n+1)\to 0$ yet satisfy $H_{2m}-H_m \ge 1/2$ and diverge to $+\infty$.

### Infinite Series Convergence Hierarchy (`unser skript.pdf` PDF pp. 94–104; `Abbott` PDF pp. 86–87; `Serie 08`, `WV1.3`)

| Test / Concept | Exact Hypothesis & Mechanism | Failure / Sharp Counterexample | Physical Locator |
|---|---|---|---|
| **Monotone criterion** | $a_k \ge 0 \implies \sum a_k$ converges iff partial sums are bounded | Dyadic grouping proves $\sum 1/k^a$ converges ($a\ge 2$) and $\sum 1/\sqrt{k}$ diverges ($\ge \sqrt{n}$) | `unser skript.pdf` `Satz 4.4`, `Ex. 4.5` (PDF pp. 94–95) |
| **Cauchy criterion for series** | $\forall\varepsilon>0\,\exists n_0\,\forall m \ge n \ge n_0: |\sum_{k=n}^m a_k|<\varepsilon$ | Necessary condition $a_k\to 0$ fails sufficiency ($1/k$); implies $|a_k|$ bound | `Def. 4.6` (PDF p. 95) |
| **Leibniz criterion** | Alternating $(-1)^k a_k$ with $a_k \downarrow 0$ converges (remainder $\le a_{n+1}$) | Conditional convergence is fragile: termwise Cauchy product of alternating $1/\sqrt{k}$ series diverges | `Ex. 4.10` (PDF p. 98); `Abbott Thm. 2.7.7` (PDF p. 86) |
| **Absolute convergence & Majoranten** | $\sum |a_k| < \infty \implies \sum a_k$ converges (triangle inequality on Cauchy tails) | Root test (`Satz 4.15`, $\sqrt[k]{|a_k|}\le q<1$) and Ratio test (`Satz 4.16`, $|a_{k+1}/a_k|\le q<1$) prove convergence via geometric majorant $\sum q^k$ | `Def. 4.11`, `Satz 4.12`, `Satz 4.15–4.16`, `Cor. 4.17` (PDF pp. 99–101) |
| **Rearrangements** | Every bijection rearrangement of an **absolutely** convergent series preserves its limit | Conditionally convergent alternating harmonic series can be rearranged to exceed $5/6$ or diverge ($\ge 0.5$ blocks) | `§4.4 Def. 4.19, Ex. 4.21, Satz 4.22` (PDF pp. 103–104); `Abbott Thm. 2.7.10` (PDF p. 87) |

---

## 4. Function Limits, Continuity, Compactness, and Uniform Limits (Ch. 5 / Abbott Ch. 4 & §6.2)

- **Cluster points & Heine equivalence (`unser skript.pdf` PDF pp. 109–110, 117–118; `Serie 08.4`):**
  - `Def. 5.1`, `Lemma 5.3`: $x_0$ is a cluster point of $M$ iff $\exists (x_n) \subset M \setminus \{x_0\}$ with $x_n \to x_0$.
  - Function limits $\lim_{x\to x_0} f(x) = L$ (`Def. 5.5` $\varepsilon$-$\delta$ $\iff$ `Satz 5.6` sequential criterion) require $x_0$ to be a cluster point.
  - Continuity (`Def. 5.14`, `Cor. 5.17`) holds **automatically** at every **isolated point** (`Def. 5.15`, `Bem. 5.16`) even when no cluster-point limit exists!
  - Density counterexample (`ana_inf_serieWV.pdf` `WV1.2`, PDF pp. 1–2): $f(x)=x$ on $\mathbb{Q}$ and $-x$ on $\mathbb{R}\setminus\mathbb{Q}$ is continuous **only at $0$** ($|f(x)-f(0)|=|x|<\delta=\varepsilon$, whereas at $a\ne 0$ rational/irrational sequences converge to $+a$ vs $-a$).
- **IVT (`Satz 5.23`, PDF pp. 121–122):** For continuous $f:[a,b]\to\mathbb{R}$ with $f(a)f(b)<0$, bisection produces nested intervals $[a_n,b_n]$ of length $(b-a)/2^{n-1}$ converging to $c$ where continuity + order comparison (`Satz 3.26`) forces $f(c)=0$. Combined with strict monotonicity, establishes root uniqueness (`WV1.4`).
- **Compactness & uniform continuity (`§5.5`, PDF pp. 131–132):** EVT (`Satz 5.28`) follows from completeness + Bolzano–Weierstrass on preimages of a supremum-approaching sequence. Heine–Cantor: continuous on closed bounded $[a,b]$ $\implies$ uniformly continuous; contrast $1/x$, which is uniformly continuous on $[a,\infty)$ ($a>0$) yet not on $(0,\infty)$.
- **Uniform convergence (`§5.7`, PDF pp. 139–140; `abbott.pdf` PDF pp. 188–189):**
  - Requires one domain-wide $n_0(\varepsilon)$: $\|f_n-f\|_\infty < \varepsilon$.
  - **Continuity theorem (`Satz 5.43` / `Abbott Thm. 6.2.6`):** $\varepsilon/3$ triangle inequality around $f_{n_0}(x)$ and $f_{n_0}(x_0)$ proves uniform limits of continuous functions are continuous.
  - **Two canonical counterexamples:**
    1. $f_n(x)=x^n$ on $[0,1]$ (`unser skript.pdf` `Ex. 5.42, 5.44`, `Fig. 5.2`): converges pointwise to discontinuous $\mathbf{1}_{\{1\}}$; quantitatively $f_n(2^{-1/n}) = 1/2$ remains $1/2$ away from $0$ for every $n$.
    2. $f_n(x)=x^2/n$ (`abbott.pdf` PDF p. 188): converges uniformly on every bounded $[-b,b]$ ($N > b^2/\varepsilon$), yet fails uniform convergence on $\mathbb{R}$ (at $x_n=\sqrt{n}$, $f_n(\sqrt{n})=1$).

---

## 5. Taylor Remainders and the Riemann / Fundamental Theorem Comparison (Ch. 6–7 / Abbott §§6.6, 7.5)

- **Taylor polynomials and Lagrange remainder (`unser skript.pdf` §6.8, PDF pp. 178–179; `abbott.pdf` §6.6, PDF pp. 211–212):**
  - `Def. 6.36`, `Satz 6.38`: $f(x) = T_{n,x_0}f(x) + \frac{f^{(n+1)}(\xi)}{(n+1)!}(x-x_0)^{n+1}$ (generalizing $n=0$ MVT `Bem. 6.39`), proved via iterated Generalized MVT (`Abbott Thm. 5.3.5`).
  - `abbott.pdf` `Ex. 6.6.4` proves uniform convergence of $\sin x$'s Taylor series on every bounded $[-R,R]$ because $|\sin^{(N+1)}(c)| \le 1$ and $R^{N+1}/(N+1)! \to 0$. `unser skript.pdf` `Fig. 6.3` notes finite-precision (`float64`) saturation limits practical polynomial error near machine epsilon.
- **Darboux integrals and FTC hypothesis difference:**

| Result | Official HU Script (`unser skript.pdf` PDF pp. 202–203, 213–218) | Abbott (`abbott.pdf` PDF pp. 244–247, §7.5) |
|---|---|---|
| Integral construction | Partitions & mesh $\Delta(\zeta)$ (`Def. 7.1`); Darboux upper/lower sums & single-point refinement tightening (`Def. 7.2`) | Equivalent Darboux partitions $L(f,P) \le U(f,P)$ (`§7.2`) |
| **FTC Evaluation `Part (i)`** | **`Satz 7.15` stated for continuous $f$ on $[a,b]$:** uses continuity $\delta$-bounds to differentiate the area function $F'(x)=f(x)$, then applies constant-difference `Korollar 6.14` to get $\int_a^b f = \Psi(b)-\Psi(a)$ | **`Thm. 7.5.1(i)` stronger generality:** holds for **any Riemann-integrable $f$ on $[a,b]$** having an antiderivative $F'=f$ everywhere (proved directly by MVT on each subinterval $[x_{k-1},x_k]$, sandwiching $F(b)-F(a)$ between $L(f,P)$ and $U(f,P)$ without requiring $f$ continuous) |
| **FTC Area Derivative `Part (ii)`** | $F(x)=\int_a^x f(t)\,dt$ satisfies $F'=f$ for continuous $f$ | **`Thm. 7.5.1(ii)`:** for any bounded integrable $g$, $G(x)=\int_a^x g$ is Lipschitz/uniformly continuous everywhere, and $G'(c)=g(c)$ at every point $c$ where $g$ is continuous (fails differentiability at jump discontinuities, `Ex. 7.5.11`) |
| Integration rules | `Satz 7.20` (Integration by parts via product rule + FTC for $C^1$), `Satz 7.22` (Substitution), `Satz 7.19` (integral-sum bounds) | `Ex. 7.5.6` ($C^1$ integration by parts), `Ex. 7.5.10` (substitution) |

## Sources

- **Pages:** HU Analysis Skript, unser skript.pdf, [pdf pp. 25–188](obsidian://learningos-material?sha256=628dc0963ee5d08d5d144c46a60406c598ab442fad7a1fc18ee436ee1cb45939&page=25)
- **Also used:** Abbott, Understanding Analysis, abbott.pdf; kleine_beweise.pdf and exercise sheets
- **Checked:** the pages exist
- **History:** Canonical synthesis prepared by the agent from the HU Analysis Skript and Abbott; not yet Aram's synthesis.

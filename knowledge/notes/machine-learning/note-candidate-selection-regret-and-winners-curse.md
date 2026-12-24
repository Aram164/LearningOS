---
id: note-candidate-selection-regret-and-winners-curse
type: note
role: synthesis
title: Candidate selection regret and the winner's curse
created: '2026-12-10'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-winners-curse
- concept-selection-regret
- concept-validation-search-overfitting
sources:
- source-aira-paper
- source-mle-star-paper
- source-mlgym-paper
- source-rd-agent-paper
contexts:
- workspace-thesis-mle-medical
---

# Candidate selection regret and the winner's curse

- **Shows:** Why validation scores inflate under candidate selection, how winner's curse and regret differ, and what an audit protocol must hold fixed.
- **Needs:** basic probability, expectation and the MLE-agent validation setting.
- **Leaves out:** a survey of agent architectures or a new estimator; derivations stay tied to the cited papers.
- **Made by:** the agent, 10 Dec 2026, from the pages named at the end.

**Scope.** This note settles one measurement question: when an agent's internal validation score rises
while its held-out score does not, which quantity is inflated, by how much, and what must be held
fixed to tell the difference between a better pool and a better choice. It carries the derivations it
needs and states its assumptions. It does not survey MLE-agent architectures (see
`note-autonomous-mle-agent-architectures`), the medical failure taxonomy (see
`note-medical-ai-validation-and-agent-experiment-design`), or experimental discipline in general (see
`note-ml-engineering-experiment-evaluation-playbook`).

## 1. Three objects that are routinely conflated

| Object | What it is | Where it lives |
|---|---|---|
| Validation search overfitting | a **process**: adaptive reuse of one validation split across a search | `concept-validation-search-overfitting` |
| Winner's curse | a **mechanism**: the selected maximum of noisy estimates is biased upward as an estimate of the selected item | `concept-winners-curse` |
| Selection regret | an **estimand**: \(R(P,S)=\max_{j\in P}\theta_j-\theta_{S(P)}\), the true quality forgone by the rule that chose | `concept-selection-regret` |

They are not aliases and neither implies the other. The cleanest demonstration is degenerate but
decisive: take candidates with **identical** latent quality (\(\tau=0\)) and noisy validation. Every
candidate is equally good, so regret is exactly zero. Validation optimism is not zero — it is
\(a_N\sigma\). A positive winner's curse with zero regret, in one line of algebra. The reverse
failure needs no algebra: a selector that is not an argmax can forgo the best candidate even when
evaluation is noiseless.

Consequence for practice: "the gap is selection bias" is not a finding. It is a hypothesis with three
components (§6), only one of which is the curse.

## 2. The model

\(N\) candidates, i.i.d.,

\[
\theta_j\sim N(\mu,\tau^2),\qquad V_j=\theta_j+\varepsilon_j,\ \varepsilon_j\sim N(0,\sigma^2),
\qquad T_j=\theta_j+\eta_j,\ \eta_j\sim N(0,\sigma_T^2),
\]

all mutually independent; \(i^*=\arg\max_j V_j\);
\(\sigma_{\text{tot}}^2=\tau^2+\sigma^2\); \(\rho=\tau^2/\sigma_{\text{tot}}^2\);
\(a_N=\mathbb E[\max_{j\le N}Z_j]\) for standard normal \(Z\), with \(a_{10}=1.5388\),
\(a_{100}=2.5076\), \(a_{1000}=3.2415\). These are computed constants, not citations.

The model is an idealisation, and §5 says exactly where it stops being one. Within it, five results
are **exact**.

**(i) The selected observation is the expected maximum of the observed scores.**
\(\mathbb E[V_{i^*}]=\mu+\sigma_{\text{tot}}a_N\).

**(ii) The selected candidate's latent quality.** Because the posterior mean is affine in \(V\),

\[
\mathbb E[\theta_{i^*}]=\sum_j\mathbb E[\mathbf 1\{i^*=j\}\,\mathbb E[\theta_j\mid V]]
=\mu+\rho\left(\mathbb E[V_{i^*}]-\mu\right)=\mu+\rho\,\sigma_{\text{tot}}\,a_N .
\]

No approximation enters: the tower property and linearity do all the work.

**(iii) Validation optimism.** \(\mathbb E[V_{i^*}-\theta_{i^*}]=a_N\sigma_{\text{tot}}(1-\rho)=a_N\sigma\sqrt{1-\rho}\).

**(iv) Regret.** With \(\mathbb E[\max_j\theta_j]=\mu+\tau a_N\),

\[
\mathbb E[R]=a_N\left(\tau-\rho\sigma_{\text{tot}}\right)=a_N\,\tau\left(1-\frac{\tau}{\sigma_{\text{tot}}}\right).
\]

**(v) The observed oracle is itself a maximum of noise.** \(\hat B=\max_j\hat T_j\) has
\(\mathbb E[\hat B]=\mu+\sqrt{\tau^2+\sigma_T^2}\,a_N\), so

\[
\mathbb E[\hat B-B]=a_N\left(\sqrt{\tau^2+\sigma_T^2}-\tau\right)
=a_N\,\sigma_T\sqrt{\frac{1-\sqrt{\rho_T}}{1+\sqrt{\rho_T}}},\qquad
\rho_T=\frac{\tau^2}{\tau^2+\sigma_T^2}.
\]

## 3. Two inflations, not one

(iii) and (v) are different quantities and move with different things. At equal noise levels they
stand in the exact ratio \(1/(1+\sqrt\rho)\): the oracle is *less* inflated than the score report,
which is why "the oracle would recover the gap" is an upper-bound argument, never an achievable plan.

Three numbers, three questions:

| Quantity | Exact | Answers |
|---|---|---|
| validation optimism | \(a_N\sigma\sqrt{1-\rho}\) | how much the reported score overstates the chosen candidate |
| observed-oracle bias | \(a_N\sigma_T\sqrt{(1-\sqrt{\rho_T})/(1+\sqrt{\rho_T})}\) | how much "best possible" overstates the pool |
| expected regret | \(a_N\tau(1-\tau/\sigma_{\text{tot}})\) | how much a perfect selector could still gain |

## 4. Correlation: exact, and milder than folklore suggests

Agent candidates are not independent — they share preprocessing, folds, seeds and scaffolds. For
**equicorrelated** standard Gaussians with correlation \(c\), write
\(Z_i=\sqrt c\,W+\sqrt{1-c}\,U_i\) with \(W,U_i\) i.i.d. standard normal and \(W\perp U_i\). Then
\(\max_i Z_i=\sqrt c\,W+\sqrt{1-c}\max_i U_i\), and since \(\mathbb E[W]=0\),

\[
\mathbb E[\max_i Z_i]=\sqrt{1-c}\;a_N .
\]

At \(N=100,\ c=0.5\): \(0.7071\times2.5076=1.773\) (simulated: 1.781). At \(c=0.9\): \(0.793\)
predicted, \(0.786\) simulated. So correlation costs a factor \(\sqrt{1-c}\) — a factor 1.41 at
\(c=0.5\), not the order-of-magnitude collapse one might expect from an effective-sample-size
intuition. **Do not carry the means-based formula \(N/(1+(N-1)c)\) into a maximum argument**; it
answers a different question and gives the wrong number.

What remains heuristic: real pools are not equicorrelated, and for a sequential tree the relevant
\(N\) is the number of independent branches, unknown a priori.

**Heteroscedastic noise** is a separate mechanism with a testable signature. If candidate \(j\) has
noise \(\sigma_j\), the argmax favours large-\(\sigma_j\) because optimism is proportional to
\(\sigma_{j^*}\). Prediction: the selected candidate should show **above-median fold-to-fold
variance**. This costs nothing but per-fold logging, and it separates "the selector chose an unstable
model" from "the selector was unlucky".

## 5. Where regret is largest

With \(t=\tau/\sigma\), the dimensionless regret is \(g(t)=t\left(1-t/\sqrt{t^2+1}\right)\).
Setting \(g'(t)=0\) gives \((t^2+1)^{3/2}=t^3+2t\), hence \(t^4+t^2-1=0\), hence

\[
t^2=\frac{\sqrt5-1}{2}=\varphi^{-1},\qquad
t^*=\varphi^{-1/2}=0.786151\ldots,\qquad
\max g=\varphi^{-5/2}=0.300283\ldots
\]

So regret peaks at \(\tau/\sigma=\varphi^{-1/2}\) with value \(0.3003\,\sigma a_N\). Two readings:
regret vanishes when candidates are homogeneous (nothing to choose) and when validation is precise
relative to diversity (the choice is easy). The dangerous regime is candidate diversity comparable to
evaluation noise, which is the normal state of a small medical validation set with a moderately
diverse search.

## 6. What a validation/test gap contains

For the selected candidate,

\[
\underbrace{\hat V_{\hat\imath}-\hat T_{\hat\imath}}_{G}
=\underbrace{(\hat V_{\hat\imath}-\theta^{\text{val}}_{\hat\imath})}_{O}
+\underbrace{(\theta^{\text{val}}_{\hat\imath}-\theta^{\text{test}}_{\hat\imath})}_{\Delta}
+\underbrace{(\theta^{\text{test}}_{\hat\imath}-\hat T_{\hat\imath})}_{N_{\text{samp}}}
\]

- \(O\), selection optimism, positive in expectation, \(\approx a_N\sigma\sqrt{1-\rho}\).
- \(\Delta\), distribution shift at the selected candidate: a population difference, may be negative,
  does not shrink with more data.
- \(N_{\text{samp}}\), test sampling: mean zero, variance set by the test set and its clustering.

**Identification.** One validation/test pair identifies \(G\) and nothing else. \(O\) needs an
independent selection split; \(\Delta\) needs an external or deliberately shifted sample;
\(N_{\text{samp}}\) needs a variance model. Hanley–McNeil AUROC standard errors, per arm: at
\(A=0.80\), \(0.0314/0.0140/0.0099\) for \(n=100/500/1000\); at \(A=0.90\),
\(0.0226/0.0101/0.0071\); multiply by \(\sqrt{1+(m-1)\rho_{\text{ICC}}}\) under clustering.

## 7. Independence fixes the report, not the decision

Select on \(A\), report on disjoint \(B\): \(\mathbb E[\hat T_B(\hat\imath)\mid\hat\imath]=\theta_{\hat\imath}\).
The reported number is now unbiased for the chosen candidate. The *choice* is still noisy:

\[
\mathbb E[\theta_{\hat\imath}]<\mathbb E[\max_j\theta_j]\ \text{whenever selection is imperfect.}
\]

Independence removes the correlation between criterion and report. It does not remove regret, and it
is not free. With budget \(n=n_{\text{sel}}+n_{\text{rep}}\), moving observations **to** the
selection set *reduces* selection noise and therefore *lowers* expected regret, while *raising*
\(\sigma_{\text{rep}}^2\) and widening the interval on the measured regret. Selection-heavy splits
minimise the level of regret; balanced splits minimise the width of its estimate. Neither dominates.

## 8. Audit protocol

1. **Sealed test.** Labels are readable only by an audit process after the pool is frozen; the agent
   process has no path. Every read is logged.
2. **No test-derived quantity in any decision** — not the generation arm, the task set, the stopping
   point, or the narrative. A test number that changes a design choice consumes that test set.
3. **Fixed \(N\).** Equal candidate budgets across generation arms, or a pre-declared subsample to
   \(N_{\min}\) by creation order — never by score. Without this, \(\Delta\hat B\) confounds a real
   improvement with a change in the order statistic.
4. **The audit oracle is an estimate, not a bound.** An independent audit split still returns a
   maximum of noisy scores, biased by (v). Report the bias term or report the assumption that makes
   it negligible; do not describe it as a lower bound.
5. **Report the final number once.** Best-of-\(k\) test readings re-introduce \(a_k\sigma_T\) at the
   reporting layer, where no selection design can undo it.
6. **Early stopping is judged by information flow and disclosure.** Stopping on a validation curve
   under a pre-declared rule is a budget mechanism; stopping when the test looks good, or reporting
   the best of several test runs, is concealment. Note that legitimate early stopping is still a
   selection event and still contributes to \(O\).

## 9. Design consequence: analyse the pairing, do not model it

Two selection rules applied to the same pool give two observations per pool. A pool×rule random
effect is **not identifiable** here: with one observation per (pool, rule) cell, that interaction and
the residual are the same term. The pairing is the design, so reduce to the within-pool contrast:

\[
d_{t,r,g}=R_{t,r,g,S_1}-R_{t,r,g,S_0},\qquad
d_{t,r,g}=\delta_0+G_g+u_t+e_{t,r,g},\quad u_t\sim N(0,\sigma_u^2),\ e\sim N(0,\sigma_e^2).
\]

The \(S\) main effect is \(\bar d\) across pools, with its standard error from the between-pool
variance of \(d\); the \(G\times S\) interaction is the difference in \(\bar d\) between arms; \(G\)
is tested on pool-level means with task blocks. Bootstrap **pools** within task×generation, never
candidates: resampling candidates would treat dependent draws as independent.

Two limits to state rather than design around. A ceiling task bounds the outcome but does not force
\(R=0\) — a selector can still forgo the best sub-ceiling candidate — so report such tasks as boundary
cases and measure whether regret is zero before asserting it. And an interaction that is estimable
may be underpowered; report the interval rather than declaring non-estimability.

## 10. Status and open questions

Read in a primary artifact and verified page by page: AIRA §5.3 magnitudes (PDF pp. 10–11), MLE-STAR
Table 5 (PDF p. 11), MLGym Tables 5–6 (PDF p. 17), R&D-Agent (PDF pp. 8–9). Those are **REPORTED**
results, re-read rather than re-run. Everything in §2–§9 is **DERIVATION** from the stated model, with
(ii), (iv), (v) and the equicorrelation result exact, and the pool-is-a-tree assumption **not**
justified.

Open: (1) is \(N_{\text{eff}}\) estimable from one pool, given the cost of repeated seeds per
candidate; (2) does \(\tau\) shrink near a ceiling, so \(\rho\) falls and the same selector becomes
relatively more biased under genuine generation improvement — this would explain a flat held-out
curve with no change in the agent; (3) are these effects worth one AUROC point on APTOS or RANZCR;
(4) can the test sets resolve 0.01; (5) how loose is the i.i.d. bound for a sequential tree;
(6) how much does heavy-tailed \(\tau\) raise regret above the Gaussian value.

---

## Sources

- **Pages:** AIRA paper, aira-2507.02554.pdf, [pdf pp. 8–17](obsidian://learningos-material?sha256=0b3cba7c7f4b8ac09bbc5814f958df61cc3b62b5cac53efd3908f2dd03ed0cad&page=8)
- **Also used:** MLE-STAR; MLGym; R&D-Agent
- **Checked:** the pages exist

---
id: note-statistical-inference-experimental-reliability
type: note
role: synthesis
title: Statistical Inference and Experimental Reliability
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-probability
- concept-conditional-probability
- concept-bayes-theorem
- concept-conditional-independence
- concept-expected-value
- concept-variance
- concept-normal-distribution
- concept-law-of-large-numbers
- concept-central-limit-theorem
- concept-statistical-estimation
- concept-hypothesis-testing
- concept-bootstrap
- concept-multiple-testing
- concept-sampling-bias
- concept-discrete-distributions
- concept-statistical-power
sources:
- source-dekking-mips
- source-blitzstein-hwang
- source-huyen-dmls
- source-sad-ss26-lectures
contexts:
- workspace-m2-exam-prep
- workspace-thesis-mle-medical
---

# Statistical Inference and Experimental Reliability

- **Shows:** Concentration bounds, Bayesian odds, paired-difference variance, Student t assumptions, skewness limits, power and comparison protocols for experimental reliability.
- **Needs:** probability, confidence intervals, hypothesis tests and basic experimental design.
- **Leaves out:** full proofs of every bound and study-specific power calculations beyond the cited pages.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis** (`note-statistical-inference-experimental-reliability`, `role: synthesis`, contexts `[workspace-m2-exam-prep, workspace-thesis-mle-medical]`).  
> **Primary sources:** `source-dekking-mips` (`dekking.pdf`, offsets: Ch. 23 `+3`, Ch. 26 `+2`, Ch. 28 `0`: pp. 345–360, 393–397, 416–428), `source-blitzstein-hwang` (`blitzstein.pdf`, pp. 70–75, 84–85, 345–346, 450–451, 483–489), `source-huyen-dmls`, and `source-sad-ss26-lectures`. Extends `note-ml-engineering-experiment-evaluation-playbook` and complements `note-sad-probability-inference-deep-plan`.

This synthesis anchors probability concentration, Bayes evidence independence, variance of paired differences, exact Student $t$ assumptions, skewness limits of asymptotic intervals, power/inversion duality, and two-sample comparison protocols.

---

## 1. Probability Bounds, Limit Laws, and the Copied-Row Counterexample (`Blitzstein pp. 483–489`)

- **Moment & Chernoff tail hierarchy (`pp. 483–484`):** For $Z \sim \mathcal{N}(0,1)$ and cutoff $a = 3$, applying Markov's inequality to $|Z|$, Chebyshev's inequality to $(Z - 0)^2$, and Chernoff optimization $\min_{t>0} 2e^{-ta}\mathbb{E}[e^{tZ}]$ ($t=3$) yields a strictly tightening ladder of valid upper bounds against the exact Gaussian tail:
  - Markov on $|Z|$: $\approx 0.27$ · Chebyshev: $1/9 \approx 0.111$ · Symmetric Chernoff: $2e^{-9/2} \approx 0.022$ · Exact tail $P(|Z|\ge 3)$: $\approx 0.0027$.
- **WLLN and CLT proof-strength nuance (`pp. 484–489`):** Chebyshev on $\operatorname{Var}(\bar{X}_n) = \sigma^2 / n$ gives $P(|\bar{X}_n - \mu| > \varepsilon) \le \frac{\sigma^2}{n\varepsilon^2} \to 0$ (WLLN under finite variance IID). By contrast, Blitzstein's CLT proof (`pp. 488–489`) expands $\log M(u) = u^2/2 + o(u^2)$, which assumes an MGF exists in a neighborhood of $0$—a stronger condition than the CLT theorem statement (finite variance only).
- **IID violation counterexample:** If $X_1 = \dots = X_n = Z$ copies a single Bernoulli trial $n$ times, $\bar{X}_n = Z$ for every $n$: $\operatorname{Var}(\bar{X}_n) = \operatorname{Var}(Z) \not\to 0$, and the empirical sample variance vanishes ($S_n^2 = 0$), causing naive IID standard error formulas $S_n / \sqrt{n}$ to report zero uncertainty on maximally correlated rows.

---

## 2. Bayes Sequential Odds, Conditional Dependence, and Total Variance (`Blitzstein pp. 70–75, 84–85, 345–346, 450–451`)

- **Sequential diagnostic odds (`pp. 70–75, 84–85`):** For latent state $D$ (`1%` rare prevalence) and tests with `95%` sensitivity and `95%` specificity, one positive result multiplies prior odds $1:99$ by likelihood ratio $\frac{0.95}{0.05} = 19$, lifting posterior to $\frac{19}{118} \approx 16.1\%$. A second result $E_2$ updates via **conditional** likelihood ratio $\frac{P(E_2 \mid D, E_1)}{P(E_2 \mid D^c, E_1)}$:
  - *Conditionally independent test:* multiplies by $19$ again $\implies \frac{361}{460} \approx 78.5\%$.
  - *Duplicated / copied test:* $P(E_2 \mid D, E_1) = P(E_2 \mid D^c, E_1) = 1$, ratio $= 1$, leaving posterior at $16.1\%$.
  - *Protocol dependence (`p. 75`):* Sampling protocols that record negative tests differ in likelihood from post-hoc match-only selection.
- **Difference variance & Eve's Law (`pp. 345–346`, `Def. 7.3.4`, `Thm. 9.5.5`):**
  $$
  \operatorname{Var}(X - Y) = \operatorname{Var}(X) + \operatorname{Var}(Y) - 2\operatorname{Cov}(X, Y), \qquad \operatorname{Var}(Y) = \mathbb{E}[\operatorname{Var}(Y\mid X)] + \operatorname{Var}(\mathbb{E}[Y\mid X]).
  $$
  Never subtract variances ($\operatorname{Var}(X-Y)\ne\operatorname{Var}(X)-\operatorname{Var}(Y)$). Pairing experimental units induces $\operatorname{Cov}(X,Y) > 0$, directly shrinking difference variance relative to unmatched independent arms.

---

## 3. Confidence Intervals, Skewness Fragility, and Bootstrap Scope (`Dekking PDF pp. 345–360`)

| Procedure | Exact Assumptions | Key Properties & Source Behavior | Physical Locator |
|---|---|---|---|
| **Normal known-$\sigma$ pivot** | i.i.d. $X_i \sim \mathcal{N}(\mu,\sigma^2)$, $\sigma$ known | Exact pivot $(\bar{X}_n - \mu)/(\sigma/\sqrt{n}) \sim \mathcal{N}(0,1)$ | `dekking.pdf` `pp. 347–348` |
| **Student $t$ interval** | i.i.d. $X_i \sim \mathcal{N}(\mu,\sigma^2)$, $\sigma^2$ unknown | Pivot $(\bar{X}_n - \mu)/(S_n/\sqrt{n}) \sim t(n-1)$ (`Eq. 23.4`); Daw Mill coal (`n=22, s=0.1294, df=21, t=2.080`) is ~50% wider than known-$\sigma$ Osterfeld (`\sigma=0.1`) due to both $s$ and heavier $t$ quantile | `§23.2`, `pp. 349–354` |
| **Studentized bootstrap CI** | Nonnormal data when $n$ is not large | Resamples $T^* = (\bar{X}_n^* - \bar{x}_n)/(S_n^*/\sqrt{n})$ with reversed quantiles $(c_u^*, c_l^*)$; software failure times yield asymmetric `(532.9, 845.0)` vs. symmetric $t(134)$ `(509.0, 804.7)`. **Warning (`note-sad-l09-2025-bootstrap-pp068-088` p. 88):** bootstrap is *not* an unconditional guarantee under dependent data, outliers, or tiny $n$ | `§23.3`, `pp. 353–356` |
| **Large-sample CLT CI (`Eq. 23.5`)** | Large $n$, finite $\sigma^2$ | Relies on asymptotic normal calibration $\pm z_{\alpha/2} s_n/\sqrt{n}$ | `§23.4`, `p. 357` |

> [!CAUTION]
> **Large-$n$ Skewness Coverage Collapse (`Dekking Table 23.3`, PDF p. 357):**  
> Even with $n = 100$ independent observations, a nominal **95%** large-sample CLT confidence interval achieves only **`0.774` coverage at $n=20$** and **`0.849` coverage at $n=100$** under skewed `Par(2.1)` sampling (`0.899` and `0.938` under `Exp(1)`). Large sample size alone does not protect symmetric intervals against skewed error distributions—relevant whenever benchmarking MLE agent runtimes, losses, or skewed clinical outcomes.

---

## 4. Statistical Power, Confidence-Set Inversion, and Paired vs. Independent Designs (`Dekking pp. 360, 393–397, 416–428`)

### Effect-Dependent Power and Compatible Inversion (`PDF pp. 393–397`)

For known $\sigma$ testing $H_0:\mu=\mu_0$ against $\mu > \mu_0$ with cutoff $c = \mu_0 + z_\alpha \sigma/\sqrt{n}$, power under alternative $\mu_1 > \mu_0$ is:
$$
\text{Power}(\mu_1) = 1 - \Phi\!\left(z_\alpha - \frac{(\mu_1 - \mu_0)\sqrt{n}}{\sigma}\right).
$$
In Dekking's freeway speed example ($\mu_0=120, n=3, \sigma=2, \alpha=0.05 \implies c=121.9$, PDF pp. 393–394), power is `0.996` at $\mu=125$, `0.829` at $\mu=123$, and only `0.059` at $\mu=120.1$—showing non-rejection never establishes equivalence unless power at the minimum detectable effect is high. Two-sided test rejection agrees identically with point-null exclusion by a $1-\alpha$ confidence interval only when statistic, tail calibration, and estimand match (e.g., matching a studentized mean CI against a median sign test can disagree).

### Paired Differences vs. Independent Equal/Unequal-Variance Comparisons

1. **Paired design (`Dekking Ex. 23.5`, PDF p. 360 vs. `Ex. 26.5`, PDF p. 397):**  
   In 2002 Olympic 1500m speed skating ($n=23$ paired races), pairing within races and fair-lottery lane assignments justify modeling inner-minus-outer time differences $D_i \sim \mathcal{N}(\delta, \sigma^2)$ as a single sample (`mean 0.82, sd 1.78`). Contrast `Ex. 26.5` (`p. 397`), which discards magnitudes and applies a binomial sign test $\mathrm{Bin}(23, p)$ to the `15/23` outer-lane wins.
2. **Independent equal-variance pooled test (`Dekking §§28.1–28.2`, PDF pp. 416–418):**  
   When $X_1,\dots,X_n \sim \mathcal{N}(\mu_1, \sigma^2)$ and $Y_1,\dots,Y_m \sim \mathcal{N}(\mu_2, \sigma^2)$ are independent with **common** unknown $\sigma^2$, the minimum-variance pooled variance estimator (`Ex. 28.5` p. 428) $S_p^2 = \frac{(n-1)S_X^2 + (m-1)S_Y^2}{n+m-2}$ gives an exact null distribution:
   $$
   T_p = \frac{\bar{X}_n - \bar{Y}_m}{S_p \sqrt{\frac{1}{n} + \frac{1}{m}}} \sim t(n + m - 2),
   $$
   worked on dry vs. wet drilling ($n=m=50, \mathrm{df}=98, t_p=-10.66$) and rat longevity large-sample $z$-calibration (`§28.4`, p. 423, $t_p=8.66$). For nonnormal equal-variance samples, `§28.2` switches to pooled empirical bootstrap $t_p^*$.
3. **Independent unequal-variance test (`Dekking §28.3`, PDF pp. 420–421; `Exs. 28.4–28.6`, p. 428):**  
   When $\sigma_X^2 \ne \sigma_Y^2$ (cloud-seeding rainfall: $s_X^2=77521$ vs. $s_Y^2=423524$, `n=m=26`), $S_p^2$ is **biased** (`Ex. 28.6`) unless $n=m$ (where numerically $T_p = T_d$, `Ex. 28.4`), while the nonpooled estimator $S_d^2 = \frac{S_X^2}{n} + \frac{S_Y^2}{m}$ yields $T_d = (\bar{X}_n - \bar{Y}_m)/S_d$.

> [!NOTE]
> **Textbook Boundary vs. General Statistical Practice (`dekking.pdf` §28.3, PDF p. 421):**  
> Dekking explicitly states that $T_d$ does **not** follow a $t$-distribution even when both samples are normal (*"Unfortunately, its distribution is not a $t$-distribution, not even in the case of normal samples"*) and **omits the Welch–Satterthwaite degrees-of-freedom approximation**, substituting empirical nonpooled bootstrap $t_d^*$ instead. When designing external MLE-agent paired/unpaired benchmark protocols (extension to `note-ml-engineering-experiment-evaluation-playbook`), keep Dekking's exact `§28.3` bootstrap route distinct from Curator-added Welch–Satterthwaite or paired-bootstrap methods, and remember skewed small-$n$ data (`Table 23.3`) can still undermine normal and naive bootstrap intervals.

### Order statistics of selection: exact facts worth not re-deriving

When a candidate is chosen as the argmax of noisy scores, three quantities separate cleanly, and
confusion between them is the most common error in evaluating a search. Let candidate quality be
`θ ~ N(μ, τ²)` and evaluation noise `σ²`, with `a_N = E[max of N standard normals]` (`a₁₀ = 1.5388`,
`a₁₀₀ = 2.5076`, `a₁₀₀₀ = 3.2415`).

- validation optimism `= a_N σ √(1−ρ)`, with `ρ = τ²/(τ²+σ²)`;
- observed-oracle bias `= a_N σ_T √((1−√ρ_T)/(1+√ρ_T))`, for test-noise `σ_T`;
- expected regret `= a_N τ (1 − τ/√(τ²+σ²))`, maximised at `τ/σ = φ^(−1/2) = 0.7862` with value
  `φ^(−5/2) σ a_N = 0.3003 σ a_N`.

All three are exact under the model, by the tower property and the affinity of the Gaussian
posterior mean — there is no asymptotic correction. Two traps: the means-based effective-sample-size
formula `N/(1+(N−1)c)` does **not** apply to maxima, where equicorrelation `c` instead multiplies
`a_N` by `√(1−c)` (`1.773` rather than `2.508` at `N=100, c=0.5`); and positive optimism does not
imply positive regret, since `τ=0` gives optimism `a_N σ` with regret exactly zero. Full argument and
its assumptions: `note-candidate-selection-regret-and-winners-curse`.

## Sources

- **Pages:** A Modern Introduction to Probability and Statistics, dekking.pdf, [pdf pp. 345–428](obsidian://learningos-material?sha256=b334aedac636d94bc89807e81d7ee838c67edb0c5304c492c139d6cb5d65f7e8&page=345)
- **Also used:** Introduction to Probability, blitzstein.pdf, pdf pp. 70–75, 84–85, 345–346, 450–451, 483–489; Huyen DMLS; SaD slides
- **Checked:** the pages exist
- **History:** Canonical synthesis prepared by the agent from Dekking, Blitzstein–Hwang, Huyen and SaD slides; not yet Aram's synthesis.

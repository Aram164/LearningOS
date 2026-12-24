---
id: note-math-foundations-consolidation-exercise-bank
type: note
role: exercise-bank
title: Mathematical Foundations — Consolidation Exercise Bank
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-real-numbers
- concept-sequences-convergence
- concept-limits-continuity
- concept-uniform-convergence
- concept-differentiation
- concept-linear-algebra
- concept-variance
- concept-convexity
- concept-gradient-descent
- concept-regularization
- concept-bayes-theorem
- concept-hypothesis-testing
- concept-bootstrap
- concept-central-limit-theorem
- concept-singular-value-decomposition
- concept-principal-component-analysis
- concept-kullback-leibler-divergence
- concept-posterior-predictive-distribution
- concept-statistical-power
- concept-condition-number
- concept-strong-convexity
sources:
- source-analysis-skript
- source-abbott-understanding-analysis
- source-mml
- source-murphy-pml1
- source-dekking-mips
- source-blitzstein-hwang
contexts:
- workspace-m2-exam-prep
- workspace-aml-exam-prep
- workspace-thesis-mle-medical
---

# Mathematical Foundations — Consolidation Exercise Bank

- **Shows:** Fifteen active-scope exercises across analysis, linear algebra, calculus, probabilistic ML and statistical inference with worked solutions.
- **Needs:** the mathematical foundations topics and their source pages.
- **Leaves out:** candidate six on LP duality and exercises outside the active scope; solutions are operator-drafted.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical practice asset** (`note-math-foundations-consolidation-exercise-bank`, `role: exercise-bank`, `authorship: operator-drafted`, `semantic_review: unreviewed`).  
> **Scope & exclusions:** Curates all **15 active-scope** exercises across Campaign II (`sources`: `source-analysis-skript`, `source-abbott-understanding-analysis`, `source-mml`, `source-murphy-pml1`, `source-dekking-mips`, `source-blitzstein-hwang`). Candidate #6 (`Korte–Vygen` LP dual certificate, PDF pp. 76–77) is intentionally excluded per the ICOP drop. None of these items is marked completed by Aram.

---

## 1. HU Analysis & Real Analysis Proofs

**E1.** Using Abbott `Def. 1.3.2` / `Lemma 1.3.8`, prove $\sup(c + A) = c + \sup A$ for $c \in \mathbb{R}$ and nonempty bounded-above $A \subset \mathbb{R}$, and explain why $S = \{r \in \mathbb{Q} : r^2 < 2\}$ proves Completeness fails in $\mathbb{Q}$ (`abbott.pdf` PDF pp. 29–31; `unser skript.pdf` PDF pp. 25–27 `Rem. 2.13`).

> [!success]- Solution
> 1. Let $s = \sup A$. For every $a \in A$, $a \le s \implies c + a \le c + s$, so $c + s$ is an upper bound of $c + A$. Conversely, given any $\varepsilon > 0$, `Lemma 1.3.8` gives $a \in A$ with $a > s - \varepsilon \implies c + a > (c + s) - \varepsilon$. By `Lemma 1.3.8`, $c + s = \sup(c + A)$.
> 2. $S \subset \mathbb{Q}$ is nonempty ($1 \in S$) and bounded above in $\mathbb{Q}$ ($2$ upper-bounds $S$). If $s = \sup_{\mathbb{Q}} S = p/q \in \mathbb{Q}$ ($\gcd(p,q)=1$) existed, $s^2 < 2$ and $s^2 > 2$ both fail by constructing rational tweaks keeping strict inequalities (`Ex. 1.3.6`), forcing $p^2 = 2q^2$ (`unser skript.pdf` `Rem. 2.13`), a parity contradiction. Hence $\sup_{\mathbb{Q}} S$ does not exist in $\mathbb{Q}$.

**E2.** Decide whether $s_{n+1} - s_n \to 0$ guarantees a real sequence $(s_n)$ is Cauchy or bounded (`abbott.pdf` p. 82 `Ex. 2.6.5`).

> [!success]- Solution
> **No.** Let $s_n = \sum_{k=1}^n \frac{1}{k}$ (harmonic partial sums). Adjacent increments satisfy $s_{n+1} - s_n = \frac{1}{n+1} \to 0$. Yet for every $m \ge 1$,
> $$
> s_{2m} - s_m = \sum_{k=m+1}^{2m} \frac{1}{k} \ge m \cdot \frac{1}{2m} = \frac{1}{2},
> $$
> violating the Cauchy criterion ($\varepsilon = 1/2$) and growing unboundedly ($s_{2^r} \ge 1 + r/2$).

**E3.** Prove $\lim_{x \to 1}(5x - 1) = 4$ twice: first directly from `Def. 5.5` ($\varepsilon$-$\delta$), then via `Satz 5.6` (Heine sequential criterion) (`Pd3szO-ana_inf_serie08.pdf` PDF p. 2 `Ex. 8.4`; `unser skript.pdf` PDF pp. 109–110).

> [!success]- Solution
> - **$\varepsilon$-$\delta$ (`Def. 5.5`):** Given $\varepsilon > 0$, choose $\delta = \varepsilon/5 > 0$. For all $x$ with $0 < |x - 1| < \delta$:
>   $|(5x - 1) - 4| = 5|x - 1| < 5(\varepsilon/5) = \varepsilon$.
> - **Sequential (`Satz 5.6`):** $1$ is a cluster point of $\mathbb{R}$. For any $(x_n)$ in $\mathbb{R}\setminus\{1\}$ with $x_n \to 1$, sequence limit arithmetic (`Satz 3.25`) gives $\lim_{n\to\infty}(5x_n - 1) = 5\lim x_n - 1 = 5(1) - 1 = 4$. Hence $\lim_{x\to 1}(5x-1)=4$.

**E4.** Contrast the proof dependency order of Rolle's theorem and the Mean Value Theorem between `unser skript.pdf` (PDF pp. 155–157) and `abbott.pdf` (PDF pp. 167–168), and prove $f_n(x) = x^n$ on $[0, 1]$ converges pointwise to a discontinuous limit and therefore non-uniformly (`unser skript.pdf` PDF pp. 139–140).

> [!success]- Solution
> 1. **HU dependency (`Satz 6.12 -> Korollar 6.13`):** HU combines `Satz 5.28` (EVT) and `Lemma 6.11` ($f'(x_0)=0$) on the secant deviation $h(x)=f(x)-\ell(x)$ to prove **MVT first** (`Satz 6.12`), then deduces **Rolle (`Korollar 6.13`)** immediately by setting $\frac{f(b)-f(a)}{b-a}=0$ (`kleine_beweise.pdf` p. 2 requires this order). **Abbott** reverses steps 2–3: it proves **Rolle first (`Thm. 5.3.1`)** directly when $f(a)=f(b)$ and then derives **MVT (`Thm. 5.3.2`)** via $d(x)$.
> 2. **Non-uniformity of $x^n$:** For $x \in [0,1)$, $x^n \to 0$; for $x=1$, $1^n=1$. Thus $f(x)=\mathbf{1}_{\{1\}}(x)$ is discontinuous at $1$. By `Satz 5.43` / `Thm. 6.2.6`, a uniform limit of continuous functions must be continuous, so convergence cannot be uniform (explicitly, at $x_n = 2^{-1/n} \in [0,1)$, $|f_n(x_n) - f(x_n)| = \frac{1}{2}$ for all $n$).

---

## 2. Linear Algebra, SVD, and PCA

**E5.** Compute the singular values and an orthonormal right-null vector of $A = \begin{bmatrix} 1 & 0 & 1 \\ -2 & 1 & 0 \end{bmatrix}$ (`mml-book.pdf` PDF pp. 130–131 `Ex. 4.13`), and explain why $A_{\mathrm{sym}} = \operatorname{diag}(2, -1)$ invalidates an unqualified "EVD equals SVD for all symmetric matrices" remark (`p. 133`).

> [!success]- Solution
> 1. Form $A^\top A = \begin{bmatrix} 5 & -2 & 1 \\ -2 & 1 & 0 \\ 1 & 0 & 1 \end{bmatrix}$. Its characteristic polynomial satisfies $\det(\lambda I - A^\top A) = \lambda(\lambda - 6)(\lambda - 1) = 0$, giving eigenvalues $6, 1, 0$. Thus $\sigma_1 = \sqrt{6}$, $\sigma_2 = 1$, and $\sigma_3 = 0$. Solving $(A^\top A)v = 0$ yields unnormalized $(-1, -2, 1)^\top$ (check: $A(-1,-2,1)^\top = (0,0)^\top$), normalized to $v_3 = \frac{1}{\sqrt{6}}(-1,-2,1)^\top$.
> 2. $A_{\mathrm{sym}} = \operatorname{diag}(2,-1)$ is symmetric but **indefinite**: its EVD has diagonal eigenvalues $(2, -1)$ with $P=P^{-1}=I_2$, whereas SVD requires **nonnegative** singular values $(2, 1)$, shifting $U = \operatorname{diag}(1,-1) \ne V = I_2$. Exact equivalence $U=V$ and $\Sigma = D$ requires $A$ to be **symmetric PSD**.

**E6.** Derive the PCA identity $J_M = \operatorname{tr}(C^\top S C) = \operatorname{tr}(S) - \operatorname{tr}(B^\top S B)$ for orthonormal $[B \mid C] \in \mathbb{R}^{D\times D}$ and centered covariance $S = \frac{1}{N}\sum_{n=1}^N x_n x_n^\top$, and explain when the optimal rank-$M$ subspace is nonunique (`mml-book.pdf` PDF pp. 333–338).

> [!success]- Solution
> 1. Since $BB^\top + CC^\top = I_D$ and $C^\top C = I_{D-M}$, $(I_D - BB^\top)x_n = CC^\top x_n$, so $\|CC^\top x_n\|_2^2 = x_n^\top C(C^\top C)C^\top x_n = x_n^\top CC^\top x_n = \operatorname{tr}(C^\top x_n x_n^\top C)$. Averaging over $n=1\dots N$ gives $J_M = \operatorname{tr}(C^\top S C) = \operatorname{tr}((I_D - BB^\top)S) = \operatorname{tr}(S) - \operatorname{tr}(B^\top S B)$.
> 2. In the eigenbasis $S = \sum_{i=1}^D \lambda_i v_i v_i^\top$, $\operatorname{tr}(B^\top S B) = \sum_{i=1}^D \lambda_i w_i$ with $w_i = \|B^\top v_i\|_2^2 \in [0,1]$ and $\sum_i w_i = M$. If $\lambda_M = \lambda_{M+1}$ (a tie at the eigenvalue cutoff), any choice of orthogonal directions inside that shared eigenspace attains the same variance, making the optimal subspace nonunique.

---

## 3. Matrix Calculus, Autodiff, and Optimization

**E7.** For $K = R^\top R \in \mathbb{R}^{N\times N}$ ($R \in \mathbb{R}^{M\times N}$), write all index cases of the order-4 Jacobian $\partial K_{pq}/\partial R_{ij}$ (`mml-book.pdf` PDF p. 164 `Eq. 5.98`), then contrast forward-mode JVP vs. reverse-mode VJP scaling for $f: \mathbb{R}^n \to \mathbb{R}^m$ (`pml1.pdf` PDF pp. 301–302, 469–470).

> [!success]- Solution
> 1. Differentiating $K_{pq} = \sum_{m=1}^M R_{mp}R_{mq}$ w.r.t. $R_{ij}$ gives:
>    $\partial_{pqij} = R_{iq}$ if $j=p \ne q$; $R_{ip}$ if $j=q \ne p$; $2R_{iq}$ if $j=p=q$; and $0$ otherwise.
> 2. Under numerator layout $J_f(x) \in \mathbb{R}^{m \times n}$: forward-mode computes columns via $n$ JVPs $J_f(x)e_j \in \mathbb{R}^m$ without storing intermediates (optimal when **$n \le m$**); reverse-mode computes rows via $m$ VJPs $e_i^\top J_f(x) \in \mathbb{R}^{1\times n}$ using cached forward activations (optimal when **$n \gg m$**, especially scalar loss $m = 1$).

**E8.** Using the Frobenius differential on $K = R^\top R$, derive the gradient $\nabla_R \mathcal{L}$ given an arbitrary upstream gradient $G = \nabla_K \mathcal{L} \in \mathbb{R}^{N \times N}$ (`mml-book.pdf` PDF pp. 162–164).

> [!success]- Solution
> By product rule, $\delta K = (\delta R)^\top R + R^\top \delta R$. Pairing with $G$:
> $$
> \delta \mathcal{L} = \operatorname{tr}(G^\top \delta K) = \operatorname{tr}(G^\top (\delta R)^\top R) + \operatorname{tr}(G^\top R^\top \delta R).
> $$
> Using $\operatorname{tr}(A^\top) = \operatorname{tr}(A)$ and cyclic permutation on the first term gives $\operatorname{tr}(R^\top (\delta R) G) = \operatorname{tr}(G R^\top \delta R) = \operatorname{tr}((R G^\top)^\top \delta R)$, and the second is $\operatorname{tr}((R G)^\top \delta R)$. Therefore $\nabla_R \mathcal{L} = R(G + G^\top)$. (When $G$ is symmetric, this simplifies to $2RG$.)

**E9.** Suppose unscaled quadratic $f(\theta) = \frac{1}{2}\|X\theta - y\|_2^2$ has Hessian $X^\top X$ with largest eigenvalue $\sigma_{\max}^2 = 10$ and smallest nonzero eigenvalue $\sigma_{\min}^2 = 0.5$. Adding ridge $\frac{\lambda}{2}\|\theta\|_2^2$ with $\lambda = 2.0$, compute the before/after condition numbers $\kappa$, exact-line-search linear contraction factors $\left(\frac{\kappa-1}{\kappa+1}\right)^2$, and maximum stable fixed GD step sizes $\eta_{\max}$ (`pml1.pdf` PDF pp. 314–316 `Eqs. 8.20, 8.29`; `mml-book.pdf` p. 236 `Ex. 7.2`).

> [!success]- Solution
> - **Unregularized ($\lambda = 0$):** $\sigma_{\min}^2 = 0.5, \sigma_{\max}^2 = 10 \implies \kappa_0 = \frac{10}{0.5} = 20.00$, contraction $\left(\frac{19}{21}\right)^2 \approx 0.8186$, and $\eta < \frac{2}{10} = \mathbf{0.200}$.
> - **With Ridge ($\lambda = 2.0$):** eigenvalues shift to $0.5 + 2.0 = 2.5$ and $10 + 2.0 = 12.0$:
>   - Strong convexity rises to $m_\lambda = 2.5$.
>   - Condition number **improves** to $\kappa_\lambda = \frac{12.0}{2.5} = \mathbf{4.80}$, lowering contraction to $\left(\frac{3.8}{5.8}\right)^2 \approx 0.429$.
>   - Smoothness increases to $L_\lambda = 12.0$, so maximum stable fixed step size **tightens** to $\eta < \frac{2}{12} \approx \mathbf{0.167}$.

---

## 4. Probabilistic ML & Information Theory

**E10.** Explain why empirical risk minimization with negative log-loss $N^{-1}\sum_{n=1}^N -\log q(x_n)$ works in practice while literal measure-theoretic $D_{\mathrm{KL}}(P_{\mathcal{D}} \parallel Q)$ diverges when $P_{\mathcal{D}}$ is atomic empirical and $Q$ is continuous (`pml1.pdf` PDF pp. 245–247 `Eqs. 6.42–6.44`).

> [!success]- Solution
> Literal KL $D_{\mathrm{KL}}(P\|Q)$ requires $P$ to be absolutely continuous w.r.t. $Q$ ($Q(A)=0 \implies P(A)=0$). The empirical measure assigns probability $1/N > 0$ to the finite support $\{x_1,\dots,x_N\}$, which has Lebesgue/continuous $Q$-measure $0$, making the true divergence infinite. Murphy p. 246 formally uses Dirac delta functions inside an integral to motivate matching densities to spikes (`C` diverges to $-\infty$, yet `q`-gradient agrees with minimizing empirical average cross-entropy `-N^{-1} \sum log q(x_n)`). Keeping empirical log-loss directly avoids measure-theoretic inconsistency while still supporting KDE or data-augmentation smoothing.

**E11.** Given prior $\theta \sim \mathcal{N}(0, I_2)$, one observation $y = 2$ at $\phi_* = (1, 0)^\top$ with noise variance $\sigma^2 = 1$, find posterior mean $m_1$, posterior covariance $S_1$, and both latent and noisy predictive variances at $\phi_{\mathrm{seen}} = (1, 0)^\top$ and $\phi_{\mathrm{unseen}} = (0, 1)^\top$ (`mml-book.pdf` PDF pp. 310–315).

> [!success]- Solution
> 1. $\Phi = [1, 0]$, so $\Lambda = S_0^{-1} + \frac{1}{\sigma^2}\Phi^\top\Phi = I_2 + \begin{bmatrix} 1 & 0 \\ 0 & 0 \end{bmatrix} = \begin{bmatrix} 2 & 0 \\ 0 & 1 \end{bmatrix} \implies S_1 = \operatorname{diag}(1/2, 1)$.
> 2. $m_1 = S_1 \Phi^\top y = \begin{bmatrix} 1/2 & 0 \\ 0 & 1 \end{bmatrix} \begin{bmatrix} 2 \\ 0 \end{bmatrix} = (1, 0)^\top$.
> 3. Along seen $\phi_{\mathrm{seen}}=(1,0)^\top$: mean $= 1$, latent var $= \phi^\top S_1 \phi = 1/2$, noisy observation var $= 1/2 + \sigma^2 = 3/2$. Along unseen $\phi_{\mathrm{unseen}}=(0,1)^\top$: mean $= 0$, latent var $= 1$ (prior variance intact), noisy observation var $= 1 + 1 = 2$.

---

## 5. Statistical Inference & Experimental Reliability

**E12.** Suppose one Bernoulli diagnostic run $Z \sim \mathrm{Bern}(0.3)$ is duplicated identically across $n = 100$ rows ($X_i = Z$). Which of WLLN, Chebyshev on $\bar{X}_n$, and the naive IID formula $\widehat{\mathrm{SE}} = S_n/\sqrt{n}$ still hold (`blitzstein.pdf` PDF pp. 484–486)?

> [!success]- Solution
> - **$\mathbb{E}[\bar{X}_n] = 0.3$** still holds by linearity of expectation.
> - **WLLN and $\operatorname{Var}(\bar{X}_n) = \sigma^2/n$ fail:** $\bar{X}_{100} = Z$ identically, so $\operatorname{Var}(\bar{X}_{100}) = 0.3(0.7) = 0.21 \not\to 0$ and $\bar{X}_n \not\xrightarrow{P} 0.3$.
> - **Chebyshev's general inequality** $P(|\bar{X}_n - \mu| \ge \varepsilon) \le \operatorname{Var}(\bar{X}_n)/\varepsilon^2$ still holds algebraically using the *true* variance $0.21$, NOT $0.21/100$.
> - **Naive $S_n/\sqrt{n}$ fails catastrophically:** every $X_i - \bar{X}_n = 0$, giving $S_n = 0$ and falsely claiming zero sampling uncertainty!

**E13.** Under 1% prevalence and a diagnostic test with 95% sensitivity and 95% specificity, compute posterior disease probability after (a) one positive test, (b) a second conditionally independent positive test, and (c) a second test that simply copies the first (`blitzstein.pdf` PDF pp. 70–75, 84–85).

> [!success]- Solution
> - **Prior odds:** $P(D)/P(D^c) = 1:99$. **Likelihood ratio:** $\mathrm{LR} = \frac{P(+ \mid D)}{P(+ \mid D^c)} = \frac{0.95}{0.05} = 19$.
> - **(a) One positive:** posterior odds $= 19:99 \implies P(D\mid +) = \frac{19}{19+99} = \frac{19}{118} \approx \mathbf{16.10\%}$.
> - **(b) Independent second positive:** multiply odds by $19$ again $\implies 361:99 \implies \frac{361}{460} \approx \mathbf{78.48\%}$.
> - **(c) Copied test:** $P(E_2=+ \mid D, E_1=+) = 1$ and $P(E_2=+ \mid D^c, E_1=+) = 1 \implies \mathrm{LR}_2 = 1$, leaving posterior at **16.10%**.

**E14.** In Dekking's freeway test ($H_0:\mu=120$ vs $H_1:\mu>120$, $n=3$, known $\sigma=2$, level $\alpha=0.05$, critical cutoff $c=121.9$), verify power at $\mu_1 = 123$ and $\mu_1 = 120.1$, and state the exact rule determining when a two-sided $1-\alpha$ CI agrees with a level-$\alpha$ hypothesis test (`dekking.pdf` PDF pp. 393–396).

> [!success]- Solution
> 1. Standard error is $\sigma/\sqrt{n} = 2/\sqrt{3} \approx 1.1547$. Under $\mu_1 = 123$, $z = \frac{121.9 - 123}{1.1547} \approx -0.95 \implies \beta = \Phi(-0.95) = 0.1711 \implies \text{power} = \mathbf{0.829}$. Under $\mu_1 = 120.1$, $z = \frac{121.9 - 120.1}{1.1547} \approx 1.56 \implies \text{power} = 1 - \Phi(1.56) \approx \mathbf{0.059}$.
> 2. A two-sided level-$\alpha$ test rejects $H_0:\theta=\theta_0$ iff $\theta_0$ lies outside the inverted $1-\alpha$ confidence interval **only when** both use the exact same pivot statistic, tail region, and calibration (e.g., comparing a studentized mean $t$-interval against a sign/median test breaks exact duality).

**E15.** Contrast paired $t$, independent pooled $T_p$, and independent nonpooled $T_d$ across Dekking's Olympic speed skating (`Ex. 23.5`, `26.5`) and cloud-seeding rainfall (`§28.3`, $s_X^2=77521$ vs $s_Y^2=423524$), explaining (a) why pairing cuts variance, (b) why $S_p^2$ fails under unequal variances, and (c) how Dekking approximates $T_d$'s null law without Welch–Satterthwaite (`dekking.pdf` PDF pp. 356–360, 397, 416–421, 428; `blitzstein.pdf` p. 346).

> [!success]- Solution
> 1. **(a) Paired advantage (`Ex. 23.5` vs `Ex. 26.5`):** In `Ex. 23.5`, inner and outer skaters race together under randomized lanes, inducing positive $\operatorname{Cov}(X,Y)$ across pair conditions. By $\operatorname{Var}(X-Y) = \operatorname{Var}(X)+\operatorname{Var}(Y)-2\operatorname{Cov}(X,Y)$, taking within-race differences $D_i \sim \mathcal{N}(\delta,\sigma^2)$ removes race-to-race variability (`Ex. 26.5` instead runs a sign test $\mathrm{Bin}(23,p)$ on `15/23` wins).
> 2. **(b) Unequal-variance $S_p^2$ bias (`§28.3`, `Ex. 28.6`):** When $\sigma_X^2 \ne \sigma_Y^2$ and $n \ne m$, $\mathbb{E}[S_p^2(\frac{1}{n}+\frac{1}{m})] \ne \frac{\sigma_X^2}{n} + \frac{\sigma_Y^2}{m}$, whereas $S_d^2 = \frac{S_X^2}{n} + \frac{S_Y^2}{m}$ remains unbiased for $\operatorname{Var}(\bar{X}_n-\bar{Y}_m)$ (with $T_p = T_d$ algebraically when $n=m$).
> 3. **(c) Dekking's $T_d$ calibration & skewness caution:** Dekking (`PDF p. 421`) explicitly notes $T_d$ does **not** follow a $t$-distribution even for normal data, omits Welch–Satterthwaite degrees of freedom, and instead simulates the null distribution via nonpooled bootstrap $t_d^*$. Note also from `Table 23.3` (`p. 357`) that heavy skewness (`Par(2.1)`) drops 95% CLT coverage to `0.849` even at $n=100$, so inspect skewness/outliers before trusting asymptotic normal/symmetric intervals.

## Sources

- **Pages:** Mathematics for Machine Learning, mml-book.pdf, [pdf pp. 109–164](obsidian://learningos-material?sha256=3f87b70c64a35d30ec4e565b4d5cfd18fe913002d3b3bed44691c7d0838911bc&page=109)
- **Also used:** Analysis Skript; Abbott; Murphy pml1; Dekking; Blitzstein–Hwang
- **Checked:** the pages exist
- **History:** Canonical practice asset prepared by the agent; no learner verification recorded.

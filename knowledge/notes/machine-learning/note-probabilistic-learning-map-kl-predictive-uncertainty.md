---
id: note-probabilistic-learning-map-kl-predictive-uncertainty
type: note
role: synthesis
title: Probabilistic Learning, MAP, Information Theory, and Predictive Uncertainty
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-maximum-likelihood
- concept-cross-entropy
- concept-entropy
- concept-information-gain
- concept-bayes-theorem
- concept-conditional-probability
- concept-linear-regression
- concept-logistic-regression
- concept-regularization
- concept-variance
- concept-convexity
- concept-kullback-leibler-divergence
- concept-maximum-a-posteriori-estimation
- concept-posterior-predictive-distribution
sources:
- source-mml
- source-murphy-pml1
contexts:
- workspace-aml-exam-prep
- workspace-thesis-mle-medical
---

# Probabilistic Learning, MAP, Information Theory, and Predictive Uncertainty

- **Shows:** Gaussian MAP as ridge regularization, Bayesian predictive variance, logistic log-loss convexity and KL, cross-entropy and mutual information identities.
- **Needs:** Gaussian distributions, maximum likelihood, linear regression and basic information theory.
- **Leaves out:** approximate inference for deep models; the note keeps exact Gaussian and convexity statements.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis** (`note-probabilistic-learning-map-kl-predictive-uncertainty`, `role: synthesis`, contexts `[workspace-aml-exam-prep, workspace-thesis-mle-medical]`).  
> **Primary sources:** `source-mml` (`mml-book.pdf`, `PDF = printed + 6`: pp. 300–301, 306–317) and `source-murphy-pml1` (`pml1.pdf`, `PDF = printed + 30`: pp. 242–249, 373–374). Cross-links `note-regression-sad-aml-islp-bridge` and `note-aml-l05-logistic-regression`.

This note unifies Gaussian MAP regularization, full Bayesian linear predictive uncertainty, logistic-regression log-loss convexity, and information-theoretic KL divergence with their exact boundary qualifications.

---

## 1. Gaussian MAP Equivalence to Ridge Regression (`MML PDF pp. 300–301, 306–309`)

Assume fixed feature design $\Phi \in \mathbb{R}^{N \times D}$, noise variance $\sigma^2 > 0$, Gaussian likelihood $y \mid \theta, \Phi \sim \mathcal{N}(\Phi\theta, \sigma^2 I_N)$, and isotropic Gaussian prior $\theta \sim \mathcal{N}(0, b^2 I_D)$ ($b^2 > 0$):

$$
-\log p(\theta \mid X, y) = \frac{1}{2\sigma^2}\|y - \Phi\theta\|_2^2 + \frac{1}{2b^2}\|\theta\|_2^2 + \text{const}.
$$

Setting the gradient w.r.t. $\theta$ to zero and multiplying through by $\sigma^2$ recovers the penalized normal equations (`Eqs. 9.24–9.34`, `Example 9.6`):
$$
(\Phi^\top \Phi + \lambda I_D)\hat{\theta}_{\mathrm{MAP}} = \Phi^\top y, \qquad \lambda = \frac{\sigma^2}{b^2}.
$$
- **Scale distinction:** In a negative-log-likelihood-scaled objective (`\frac{1}{2\sigma^2}\|y-\Phi\theta\|_2^2`), the prior weight is $\frac{1}{2b^2}$; after factoring out $\frac{1}{\sigma^2}$, the unscaled ridge objective $\frac{1}{2}\|y-\Phi\theta\|_2^2 + \frac{\lambda}{2}\|\theta\|_2^2$ carries penalty coefficient $\lambda = \sigma^2 / b^2$. Always state which loss normalization is used before comparing prior variance $b^2$ to $\lambda$.
- **Rank-deficiency fix (`PDF p. 308`):** Whereas unregularized MLE `(Phi^T Phi)^{-1} Phi^T y` requires full column rank (`rk(\Phi)=D`, `PDF p. 300`), $\Phi^\top \Phi + \lambda I_D$ has eigenvalues $\sigma_i^2(\Phi) + \lambda \ge \lambda > 0$ and is strictly positive definite even when features are collinear or $D > N$.

---

## 2. Bayesian Posterior and Predictive Variance Separation (`MML PDF pp. 310–317`)

Extending to a general Gaussian prior $\theta \sim \mathcal{N}(m_0, S_0)$ ($S_0 \succ 0$) and completing the quadratic square in log-space (`Remark`, Eqs. 9.51–9.54, PDF p. 314) produces exact Gaussian parameter posterior $p(\theta \mid X, y) = \mathcal{N}(m_N, S_N)$:
$$
S_N^{-1} = \Lambda = S_0^{-1} + \frac{1}{\sigma^2}\Phi^\top \Phi, \qquad m_N = S_N\!\left(S_0^{-1}m_0 + \frac{1}{\sigma^2}\Phi^\top y\right).
$$

### Latent Function Uncertainty vs. Future Noisy Observation Variance (`PDF pp. 312–315`)

Averaging the likelihood of a new query point with feature vector $\phi_* = \phi(x_*)$ over the parameter posterior yields two distinct variance expressions:
1. **Latent noise-free function value $f_* = \phi_*^\top \theta$:**
   $$
   p(f_* \mid X, y, x_*) = \mathcal{N}\!\left(\phi_*^\top m_N,\; \phi_*^\top S_N \phi_*\right).
   $$
   For multiple test points $(\phi_a, \phi_b)$, the posterior predictive cross-covariance of latent evaluations is $\operatorname{Cov}(f_a, f_b \mid X, y) = \phi_a^\top S_N \phi_b$, reflecting coherent parameter draws across the curve.
2. **Future noisy observation $y_* = \phi_*^\top \theta + \varepsilon_*$ ($\varepsilon_* \sim \mathcal{N}(0, \sigma^2)$ independent):**
   $$
   p(y_* \mid X, y, x_*) = \mathcal{N}\!\left(\phi_*^\top m_N,\; \phi_*^\top S_N \phi_* + \sigma^2\right).
   $$
   Adding $+\sigma^2$ separates irreducible observation noise from epistemic parameter uncertainty $\phi_*^\top S_N \phi_*$. While the predictive mean coincides with the MAP plug-in mean because the observation map is linear in $\theta$, plug-in predictions discard $\phi_*^\top S_N \phi_*$ entirely.

- **Pointwise band & misspecification caveat (`MML PDF pp. 316–317`):** In degree-3, degree-5, and degree-7 polynomial Bayesian fits, a plausible mean curve can still accompany wide sample-function flare at data-sparse domain boundaries. Plotted $\pm\text{SD}$ regions are **pointwise** credible summaries under the assumed model—they provide neither **simultaneous** functional bands across the whole input domain nor guaranteed **frequentist** coverage when model/noise assumptions are misspecified.

---

## 3. Logistic Cross-Entropy Convexity and Finite-Minimizer Conditions (`Murphy pp. 373–374`)

Differentiating the binary logistic negative log-likelihood $\mathrm{NLL}(w) = -\frac{1}{N}\sum_{n=1}^N [y_n \log\mu_n + (1-y_n)\log(1-\mu_n)]$ ($\mu_n = \sigma(w^\top x_n)$, using $\frac{d\mu}{da}=\mu(1-\mu)$, Eqs. 10.15–10.24) gives:
$$
\nabla_w \mathrm{NLL}(w) = \frac{1}{N}\sum_{n=1}^N (\mu_n - y_n)x_n, \qquad H(w) = \frac{1}{N} X^\top S X, \quad S = \operatorname{diag}\!\big(\mu_n(1 - \mu_n)\big).
$$
- **Uniqueness qualification (`Murphy p. 374` nuance):** Because $\mu_n(1-\mu_n) > 0$, $H(w) \succeq 0$ everywhere, so $\mathrm{NLL}(w)$ is **convex**. However, $H(w) \succeq 0$ alone does **not** guarantee a unique finite minimizer:
  1. Strict convexity requires $\operatorname{rank}(X) = D$ (else null directions leave flat valleys).
  2. Existence of a **finite** minimum fails under **linearly separable data**! For a single positive sample $(x=1, y=1)$, unregularized $\log(1 + e^{-w})$ decreases monotonically toward $0$ as $w \to +\infty$ without attaining any finite stationary point. Adding L2 regularization ($\frac{\lambda}{2}\|w\|_2^2$, $\lambda > 0$) enforces strong convexity ($H + \lambda I \succeq \lambda I$) and guarantees existence and uniqueness of a finite optimum.

---

## 4. KL Divergence, Cross-Entropy, Mutual Information, and the Atomic-KL Caveat (`Murphy pp. 242–249`)

For finite discrete distributions $P, Q$ on $\mathcal{X}$, subtracting and adding $\mathbb{E}_P[\log P(X)]$ splits cross-entropy into source entropy plus relative entropy (`PDF pp. 243–245`):
$$
H(P, Q) = -\sum_{x\in\mathcal{X}} P(x)\log Q(x) = H(P) + D_{\mathrm{KL}}(P \parallel Q), \qquad D_{\mathrm{KL}}(P \parallel Q) = \sum_{x\in\mathcal{X}} P(x)\log\frac{P(x)}{Q(x)}.
$$
- **Gibbs' inequality proof (`pp. 244–245`):** On the support $A = \{x : P(x) > 0\}$, $Q(x)=0$ at any $x \in A$ makes $D_{\mathrm{KL}}(P\|Q) = +\infty$ (support / absolute-continuity requirement). When $Q(x) > 0$ on $A$, concavity of $\log$ (`Jensen`) gives:
  $$
  \sum_{x\in A} P(x)\log\frac{Q(x)}{P(x)} \le \log\left(\sum_{x\in A} Q(x)\right) \le \log 1 = 0 \implies D_{\mathrm{KL}}(P \parallel Q) \ge 0,
  $$
  with equality iff $Q(x)/P(x)$ is constant on $A$ **and** $\sum_{x\in A} Q(x) = 1$, i.e., $P = Q$.

> [!WARNING]
> **Measure-Theoretic Caveat on `Murphy p. 246` (Eqs. 6.42–6.44, Empirical KL):**  
> Murphy writes the empirical distribution of $\{x_1,\dots,x_N\}$ as a Dirac-delta sum $p_{\mathcal{D}}(x) = \frac{1}{N}\sum_n \delta(x - x_n)$ and substitutes it into a continuous integral $-\int p_{\mathcal{D}}(x)\log q(x)\,dx + C$ to equate empirical MLE with minimizing $D_{\mathrm{KL}}(p_{\mathcal{D}}\|q)$. Strictly, if $P_{\mathcal{D}}$ is discrete/atomic and $Q$ is a continuous density (atomless w.r.t. Lebesgue measure), $P_{\mathcal{D}}$ is not dominated by $Q$ and the literal measure-theoretic $D_{\mathrm{KL}}(P_{\mathcal{D}}\|Q) = +\infty$. Treat the finite training objective directly as empirical average log-loss $-\frac{1}{N}\sum_{n=1}^N \log q(x_n)$ (and smooth $P_{\mathcal{D}}$ via KDE/data augmentation before forming continuous KL divergences).

- **Asymmetry, entropy vs. variance, and mutual information (`pp. 243, 247–249`):**
  1. *Forward vs. reverse KL (`pp. 247–248`):* Fitting a constrained unimodal $q$ by minimizing $D_{\mathrm{KL}}(p\|q)$ avoids zeroing $q$ where $p>0$ (mode-covering / mean-seeking), whereas minimizing $D_{\mathrm{KL}}(q\|p)$ forces $q=0$ wherever $p\approx 0$ (mode-seeking).
  2. *Entropy $\neq$ variance (`pp. 242–243`):* Differential entropy on $\mathrm{Unif}(0, 1/8)$ is $-3$ bits; spreading two narrow Gaussian modes from $\pm 1$ to $\pm 10$ sharply raises total variance while leaving mixture entropy nearly unchanged.
  3. *Mutual information & splits (`p. 249`):* Measuring divergence from joint independence gives $I(Y;X) = D_{\mathrm{KL}}(p_{X,Y} \parallel p_X p_Y) = H(Y) - H(Y\mid X)$ (`0.19` bits gain reducing `1` bit to `0.81` bits in Murphy's binary split example), with chain rule $I(Y; X, Z) = I(Y; Z) + I(Y; X \mid Z)$.

## Sources

- **Pages:** Mathematics for Machine Learning, mml-book.pdf, [pdf pp. 300–317](obsidian://learningos-material?sha256=3f87b70c64a35d30ec4e565b4d5cfd18fe913002d3b3bed44691c7d0838911bc&page=300)
- **Also used:** Probabilistic Machine Learning, pml1.pdf, pdf pp. 242–249, 373–374
- **Checked:** the pages exist
- **History:** Canonical synthesis prepared by the agent from MML and Murphy; not yet Aram's synthesis.

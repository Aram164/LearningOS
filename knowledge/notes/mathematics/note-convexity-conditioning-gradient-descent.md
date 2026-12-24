---
id: note-convexity-conditioning-gradient-descent
type: note
role: synthesis
title: Convexity, Conditioning, and Gradient Descent
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-convexity
- concept-gradient-descent
- concept-newton-method
- concept-regularization
- concept-linear-regression
- concept-linear-algebra
- concept-differentiation
- concept-feature-scaling
- concept-condition-number
- concept-strong-convexity
sources:
- source-mml
- source-murphy-pml1
- source-aml-ss26-lectures
contexts:
- workspace-aml-exam-prep
---

# Convexity, Conditioning, and Gradient Descent

- **Shows:** Optimality tests, convexity versus strong convexity, step-size stability, condition-number scaling and ridge regularization in gradient descent.
- **Needs:** multivariate calculus, eigenvalues and the gradient descent update.
- **Leaves out:** stochastic convergence proofs and deep-network training details.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis** (`note-convexity-conditioning-gradient-descent`, `role: synthesis`, workspace `workspace-aml-exam-prep`).  
> **Primary sources:** `source-mml` (`mml-book.pdf`, `PDF = printed + 6`: pp. 235–236, 242–243), `source-murphy-pml1` (`pml1.pdf`, `PDF = printed + 30`: pp. 306–316, 322–323), and `source-aml-ss26-lectures`. Cross-links `note-aml-l06-gradient-descent` and `note-large-scale-ml-systems-mechanisms-calculations`.

This note deepens gradient descent beyond first-order lecture intuition into $C^2$ optimality tests, convexity vs. strong convexity, quadratic step-size stability, condition-number scaling, and the ridge eigenvalue shift.

---

## 1. Local Optimality and the Convexity Hierarchy (`Murphy §§8.1.1–8.1.3`, `MML §7.3`)

1. **Stationary points vs. minima (`Murphy PDF pp. 306–307`, `Fig. 8.1`):**
   - For differentiable $f$, first-order necessary optimality requires $\nabla f(x^*) = 0$. In optimization theory, "global convergence" of a local solver means converging to *some* stationary point from any initialization (`p. 306`), **not** finding a global minimum on nonconvex landscapes (which contain local minima, flat plateaus, and saddle points).
   - For $f \in C^2$: $H(x^*) = \nabla^2 f(x^*) \succeq 0$ is **necessary** for a local minimum (`Fig. 8.6` classifies 2D quadratics for PD, ND, singular PSD valleys, and indefinite saddles); $\nabla f(x^*) = 0$ together with **$H(x^*) \succ 0$** is **sufficient** for a strict local minimum.
2. **Convexity vs. strict convexity vs. $m$-strong convexity (`MML PDF pp. 242–243`; `Murphy PDF pp. 309–312`):**

| Property | $C^2$ Hessian Criterion | First-Order / Algebraic Equivalent | Minimizer Guarantee | Source |
|---|---|---|---|---|
| **Convex** | $\nabla^2 f(x) \succeq 0$ on convex domain | Supporting hyperplane / Jensen epigraph (`MML Eq. 7.31`) | Any local minimum is global; minimizer need not exist or be unique | `MML p. 243`; `Murphy p. 310` |
| **Strictly convex** | $\nabla^2 f(x) \succ 0$ is **sufficient**, *not* necessary (e.g. $x^4$ at $x=0$ has $f''(0)=0$) | Strict Jensen inequality ($x\neq y, \lambda\in(0,1)$) | At most one global minimizer; still need not exist (`e^{-x}`) | `Murphy pp. 310–311` |
| **$m$-Strongly convex** ($m>0$) | **$\nabla^2 f(x) \succeq m I$** everywhere | $f(x) - \frac{m}{2}\|x\|_2^2$ is convex (`Eq. 8.10`); monotone inner product (`Eq. 8.9`) | **Existence and uniqueness** of global minimum + linear quadratic convergence | `Murphy §8.1.3.4`, `pp. 310–311` |

- **Nonsmooth optimization (`Murphy §8.1.4.1`, PDF pp. 311–314):** Where kinks exist (`|x|` at $0$), directional subgradients $g \in \partial f(x)$ (`Eqs. 8.13–8.14`) generalize the supporting hyperplane condition $f(y) \ge f(x) + g^\top(y - x)$.

---

## 2. Two Source Terminological Clarifications in `pml1.pdf` (`PDF pp. 311, 314–315`)

Direct inspection of `pml1.pdf` resolves two nuances that must not be conflated:

1. **Function Lipschitz continuity vs. gradient Lipschitz continuity ($L$-smoothness, `PDF pp. 311, 315`):**  
   On PDF p. 311 (`§8.1.4, Eq. 8.11`), Murphy defines $L$-Lipschitz continuity **of the function $f$ itself**: $|f(x_1) - f(x_2)| \le L|x_1 - x_2|$. Yet on PDF p. 315 he writes: *"More generally, setting $\eta < 2/L$, where $L$ is the Lipschitz constant of the gradient (Section 8.1.4), ensures convergence"* (and states no explicit $O(1/t)$ sublinear proof). Keep the definitions distinct:
   - **$L_f$-Lipschitz function** ($\|g(x)\| \le L_f$): bounds step change of $f$ (satisfied by nonsmooth $|x|$, *violated* globally by quadratic $x^2$).
   - **$L$-smooth / $L$-Lipschitz gradient** ($\|\nabla f(x)-\nabla f(y)\| \le L\|x-y\|$, equivalently $\nabla^2 f(x) \preceq L I$ for $C^2$): guarantees the quadratic upper bound and descent stability under $\eta < 2/L$.
2. **Eq. (8.19) & Fig. 8.11 Rosenbrock valley passage (`PDF pp. 314–315`):**  
   Murphy introduces $L(\theta) = 0.5(\theta_1^2 - \theta_2)^2 + 0.5(\theta_1 - 1)^2$ (`Eq. 8.19`) as *"consider the convex function"* and captions `Fig. 8.11` as *"Steepest descent on a simple convex function"* (`even though this is a convex problem`). Computing the Hessian shows this function (the scaled 2D Rosenbrock objective) is **not convex globally**:
   $$
   \nabla^2 L(\theta) = \begin{bmatrix} 6\theta_1^2 - 2\theta_2 + 1 & -2\theta_1 \\ -2\theta_1 & 1 \end{bmatrix}, \qquad \det \nabla^2 L(\theta) = 2\theta_1^2 - 2\theta_2 + 1.
   $$
   At $\theta = (0, 1)^\top$, $H_{11}(0, 1) = -1 < 0$ and $\det H(0, 1) = -1 < 0$ (explicit chord check along $\theta_2 = 1$: $L(\pm 0.5, 1)$ averages to $0.90625 < 1 = L(0, 1)$). While Eq. (8.19) shares Rosenbrock's unique global minimum $(1, 1)$ (where $H(1,1) = \begin{bmatrix} 5 & -2 \\ -2 & 1 \end{bmatrix} \succ 0$), treat the valley itself as a **nonconvex narrow-banana benchmark** rather than a convex function.

---

## 3. Conditioning, Step-Size Stability, Line Search, and Damping (`MML pp. 235–236`; `Murphy pp. 314–323`)

- **Descent direction (`Murphy Eq. 8.18`, PDF p. 314):** Updating $\theta_{t+1} = \theta_t + \eta d_t$ decreases $L$ locally for small $\eta > 0$ whenever $d_t^\top g_t < 0$.
- **Exact convex quadratic stability (`Murphy Eq. 8.20`, PDF p. 314):** For $L(\theta) = \frac{1}{2}\theta^\top A\theta + b^\top\theta + c$ with $A \succeq 0$ and largest eigenvalue $\lambda_{\max}(A) > 0$, fixed-step steepest descent achieves global convergence **iff**:
  $$
  \eta < \frac{2}{\lambda_{\max}(A)}.
  $$
  Choosing $\eta > 2/\lambda_{\max}(A)$ causes overshoot oscillation and divergence (`Fig. 7.3` in `MML p. 235`; `Fig. 8.11` in `Murphy p. 315`).
- **Condition number $\kappa$ & convergence rate (`MML Ex. 7.2`, PDF p. 236; `Murphy Eqs. 8.28–8.29`, PDF p. 316):**  
  For symmetric positive-definite $A$ with condition number $\kappa = \lambda_{\max}(A)/\lambda_{\min}(A) \ge 1$ (or linear least squares $\|Ax-b\|_2^2$ with $\kappa(A) = \sigma_{\max}(A)/\sigma_{\min}(A)$), exact 1D line search (`Eqs. 8.21–8.26`) obeys the worst-case linear contraction factor:
  $$
  \frac{L(\theta_t) - L(\theta^*)}{L(\theta_0) - L(\theta^*)} \le \left(\frac{\kappa - 1}{\kappa + 1}\right)^{2t}.
  $$
  As $\kappa \gg 1$ (elongated elliptical contours), $\left(\frac{\kappa-1}{\kappa+1}\right)^2 \to 1 - \frac{4}{\kappa}$, creating slow valley zigzagging. Practical remedies span preconditioning $P^{-1}(Ax-b)=0$ (`MML p. 236`), Armijo backtracking line search (`Murphy Eq. 8.27`), adaptive undo-and-shrink heuristics (`MML §7.1.1`), momentum (`MML §7.1.2`), and trust-region Tikhonov-damped Newton steps $\delta = -(H + \lambda I)^{-1}g$ (`Murphy Eq. 8.52`, PDF p. 322).
- **Minibatch SGD (`Murphy §8.4`, PDF p. 323):** Unbiased minibatch estimates ($B \ll N$) yield faster early training progress per compute unit than full-batch GD (illustrated via the duplicated-dataset thought experiment), complementing large-batch linear LR scaling and warmup (`note-large-scale-ml-systems-mechanisms-calculations` §2).

---

## 4. Ridge Regularization: Conditioning Improves While Maximum Stable Step Size Tightens

Consider unscaled ridge regression on $X \in \mathbb{R}^{N \times D}$ with regularization strength $\lambda > 0$:
$$
L_\lambda(\theta) = \frac{1}{2}\|X\theta - y\|_2^2 + \frac{\lambda}{2}\|\theta\|_2^2 \implies H_\lambda = \nabla^2 L_\lambda(\theta) = X^\top X + \lambda I_D.
$$
Let $\sigma_1^2 \ge \dots \ge \sigma_D^2 \ge 0$ be the eigenvalues of $X^\top X$ ($\sigma_i = \sigma_i(X)$). Adding $\lambda I_D$ shifts every Hessian eigenvalue uniformly to $\mu_i(\lambda) = \sigma_i^2 + \lambda$:

1. **Strong convexity increases ($m_\lambda = \sigma_D^2 + \lambda \ge \lambda > 0$):** Cures rank deficiency ($\sigma_D^2 = 0$) and guarantees a unique finite minimizer.
2. **Condition number decreases ($\kappa_\lambda = \frac{\sigma_1^2 + \lambda}{\sigma_D^2 + \lambda}$):** Whenever $\sigma_D^2 < \sigma_1^2$, adding equal positive shift $\lambda$ compresses the relative spectral spread (`\kappa_\lambda < \kappa_0`), accelerating well-scaled line-search contraction $\left(\frac{\kappa_\lambda - 1}{\kappa_\lambda + 1}\right)^2$.
3. **Largest eigenvalue increases ($L_\lambda = \sigma_1^2 + \lambda$), tightening $\eta_{\max}$:** By `Eq. (8.20)`, the maximum stable fixed gradient-descent step size becomes:
   $$
   \eta < \frac{2}{\sigma_{\max}^2(X) + \lambda} < \frac{2}{\sigma_{\max}^2(X)}.
   $$
   Regularization makes the valley rounder in *relative* curvature ($\kappa$), **not** shallower in its steepest direction—so larger $\lambda$ **shrinks (tightens)** the stable fixed learning-rate window. *(Concrete check: eigenvalues $0.5$ and $10$ with $\lambda = 2.0$ reduce $\kappa$ from $10/0.5 = 20.00$ to $12/2.5 = 4.80$, while lowering $\eta_{\max}$ from $2/10 = 0.200$ to $2/12 \approx 0.167$.)*

## Sources

- **Pages:** Mathematics for Machine Learning, mml-book.pdf, [pdf pp. 235–243](obsidian://learningos-material?sha256=3f87b70c64a35d30ec4e565b4d5cfd18fe913002d3b3bed44691c7d0838911bc&page=235)
- **Also used:** Probabilistic Machine Learning, pml1.pdf, pdf pp. 306–323; AML lecture slides
- **Checked:** the pages exist
- **History:** Canonical synthesis prepared by the agent from MML, Murphy and the AML slides; not yet Aram's synthesis.

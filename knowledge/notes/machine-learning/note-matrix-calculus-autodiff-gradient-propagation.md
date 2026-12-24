---
id: note-matrix-calculus-autodiff-gradient-propagation
type: note
role: synthesis
title: Matrix Calculus, Autodiff, and Gradient Propagation
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-chain-rule
- concept-backpropagation
- concept-neural-network
- concept-differentiation
- concept-taylor-series
- concept-linear-algebra
- concept-vanishing-gradients
- concept-gradient-descent
- concept-weight-decay
- concept-dropout
- concept-data-parallelism
- concept-jacobian
sources:
- source-mml
- source-murphy-pml1
- source-aml-ss26-lectures
contexts:
- workspace-aml-exam-prep
---

# Matrix Calculus, Autodiff, and Gradient Propagation

- **Shows:** Numerator-layout matrix calculus, forward and reverse automatic differentiation, Hessians and gradient propagation pathologies through residual and regularized networks.
- **Needs:** vector calculus, Jacobians and the L09 backpropagation mechanics.
- **Leaves out:** implementation of autodiff frameworks beyond the cited forward and reverse rules.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis** (`note-matrix-calculus-autodiff-gradient-propagation`, `role: synthesis`, workspace `workspace-aml-exam-prep`).  
> **Primary sources:** `source-mml` (`mml-book.pdf`, `PDF = printed + 6`: pp. 158–174), `source-murphy-pml1` (`pml1.pdf`, `PDF = printed + 30`: pp. 301–302, 468–488), and `source-aml-ss26-lectures`. Cross-links `note-aml-l09-backpropagation` and `note-large-scale-ml-systems-mechanisms-calculations`.

This note connects numerator-layout matrix calculus, reverse-mode vs. forward-mode automatic differentiation, $C^2$ Hessians, and multi-layer gradient propagation pathologies.

---

## 1. Numerator-Layout Conventions and Tensor Flattening (`MML pp. 158–164`, `Murphy pp. 301–302`)

Both MML and Murphy adopt **numerator layout**: for $f: \mathbb{R}^n \to \mathbb{R}^m$, the Jacobian $J_f(x) = \frac{df}{dx} \in \mathbb{R}^{m \times n}$ puts output components along **rows** and input variables along **columns** (`pml1.pdf` Eq. 7.249; `mml-book.pdf` Eq. 5.58). In particular, the gradient of a scalar function $f:\mathbb{R}^n \to \mathbb{R}$ is a $1 \times n$ **row vector** $\nabla f(x) = \frac{\partial f}{\partial x}$.

- **Dual contraction identity (`MML p. 158–161`):** Pushing forward an input tangent $v \in \mathbb{R}^n$ produces output tangent $J_f(x)v \in \mathbb{R}^m$. Pulling back an upstream column sensitivity $g \in \mathbb{R}^m$ satisfies $g^\top(J_f(x)v) = (J_f(x)^\top g)^\top v$, yielding input column gradient $J_f(x)^\top g$ (or row vector $g^\top J_f(x)$).
- **Matrix derivatives: tensor vs. vectorization (`MML pp. 162–164`, `Example 5.13`):** Differentiating an $m \times n$ matrix $A$ w.r.t. a $p \times q$ matrix $B$ formally forms an order-4 tensor $J \in \mathbb{R}^{(m\times n)\times (p\times q)}$ with entries $J_{ijkl} = \partial A_{ij}/\partial B_{kl}$. Alternatively, flattening via consistent vectorization reduces derivatives to standard matrix Jacobians.
  - **Gram matrix derivative (`Example 5.13`, PDF pp. 163–164, Eq. 5.98):** For $K = R^\top R \in \mathbb{R}^{N\times N}$ with $R \in \mathbb{R}^{M\times N}$, $K_{pq} = \sum_{m=1}^M R_{mp}R_{mq}$, so $\frac{dK}{dR} \in \mathbb{R}^{(N\times N)\times (M\times N)}$ has entries:
    $$
    \frac{\partial K_{pq}}{\partial R_{ij}} = \begin{cases}
    R_{iq} & \text{if } j = p,\; p \ne q, \\
    R_{ip} & \text{if } j = q,\; p \ne q, \\
    2R_{iq} & \text{if } j = p,\; p = q, \\
    0 & \text{otherwise.}
    \end{cases}
    $$
  - **Frobenius pullback (differential shortcut):** Taking the linear differential $\delta K = (\delta R)^\top R + R^\top \delta R$ and contracting with an upstream gradient $G \in \mathbb{R}^{N\times N}$ via cyclic trace invariance gives:
    $$
    \langle G, \delta K \rangle_F = \operatorname{tr}\!\big(G^\top (\delta R)^\top R\big) + \operatorname{tr}\!\big(G^\top R^\top \delta R\big) = \operatorname{tr}\!\big((RG)^\top \delta R\big) + \operatorname{tr}\!\big((RG^\top)^\top \delta R\big) \implies \nabla_R \mathcal{L} = R(G + G^\top).
    $$
  - **Affine and elementwise layers (`MML Ex. 5.12`, `Murphy Eqs. 13.71–13.74`):** For $z = Ax$, $\delta z = (\delta A)x + A\,\delta x \implies \nabla_A \mathcal{L} = g x^\top$ and $\nabla_x \mathcal{L} = A^\top g$. Passing through $a = \sigma(z)$ scales upstream $g$ to $g \odot a \odot (1 - a)$ prior to the linear pullback (linking directly to AML VL09 `p27`'s remark that $\partial z / \partial W = a$ is a chain-rule VJP shorthand rather than a standalone matrix Jacobian).

---

## 2. Automatic Differentiation: Forward JVP vs. Reverse VJP (`MML pp. 165–170`, `Murphy pp. 301–302, 468–471`)

Automatic differentiation computes exact derivatives to machine precision (distinct from symbolic expression swell and numerical finite differences) by parenthesizing the composed Jacobian chain $J_{f_K \circ \dots \circ f_1} = J_K J_{K-1} \cdots J_1$ (`MML §§5.6.2, Ex. 5.14`, `Murphy §13.3 Algs. 13.1–13.2`):

| Mode | Primitive | Evaluation Direction | Cost for $f: \mathbb{R}^n \to \mathbb{R}^m$ | Memory / Control-Flow Caveat |
|---|---|---|---|---|
| **Forward mode (`Alg. 13.1`)** | **JVP** $J_f(x)v \in \mathbb{R}^m$ | Right-to-left (propagates tangent basis $e_1,\dots,e_n$) | $n$ passes; optimal when **$n \le m$** | Constant activation memory; no parse tree needed |
| **Reverse mode (`Alg. 13.2`)** | **VJP** $u^\top J_f(x) \in \mathbb{R}^{1 \times n}$ | Left-to-right / backward (propagates adjoint rows) | $m$ passes; optimal when **$n \gg m$** (scalar ML loss $m = 1$) | Must cache forward intermediates in a parse tree/tape; dynamic loops and conditionals alter the graph per pass (`MML p. 170`) |

- **Matrix calculus identities (`MML §5.5 Eqs. 5.99–5.108`, PDF p. 164):** Collects trace, determinant ($\partial \log|X|/\partial X = (X^{-1})^\top$), inverse ($\partial X^{-1}/\partial X_{ij} = -X^{-1}E_{ij}X^{-1}$), and quadratic gradient forms.
- **Systems execution bridge (`note-large-scale-ml-systems-mechanisms-calculations` §3):** Separating input-activation VJP (`B`: $\frac{\partial \mathcal{L}}{\partial a^{(l-1)}} = W^{(l)\top} \delta^{(l)}$) from parameter-weight VJP (`W`: $\frac{\partial \mathcal{L}}{\partial W^{(l)}} = \delta^{(l)} a^{(l-1)\top}$) enables zero-bubble 1F1B pipeline schedules to defer `W` while keeping `B` on the critical inter-stage path.

---

## 3. $C^2$ Hessians, Multivariate Taylor Expansion, and HVP Absence (`MML pp. 170–174`, `Murphy p. 302`)

- **Hessian symmetry (`MML §5.7`, `Murphy §7.8.6 Eq. 7.255`):** For twice continuously differentiable scalar functions $f: \mathbb{R}^n \to \mathbb{R}$, Clairaut/Schwarz symmetry makes $H_f(x) = \nabla^2 f(x) = \frac{\partial}{\partial x}(\nabla f(x))^\top \in \mathbb{R}^{n \times n}$ symmetric ($H_{ij} = H_{ji}$). Vector fields $\mathbb{R}^n \to \mathbb{R}^m$ yield an $(m \times n \times n)$ third-order tensor (`MML p. 171`).
- **Multivariate Taylor expansion (`MML §5.8 Defs. 5.7–5.8, Eqs. 5.148–5.160`, `Ex. 5.15`):** Using step $\delta = x - x_0$ and $1 \times D$ row gradient $(\nabla f)(x_0)$:
  $$
  f(x_0 + \delta) = f(x_0) + (\nabla f)(x_0)\delta + \frac{1}{2}\delta^\top H(x_0)\delta + R_2(x_0,\delta), \qquad \delta^\top H(x_0)\delta = \operatorname{tr}\!\big(H(x_0)\delta\delta^\top\big),
  $$
  with degree-3 terms contracting $\nabla^3 f$ against $\delta^3 = \delta \otimes \delta \otimes \delta$ (`Fig. 5.13`), worked explicitly on $f(x,y) = x^2 + 2xy + y^3$ around $(1,2)$ (`Eqs. 5.161–5.173c`).

> [!NOTE]
> **Verified Source Coverage Boundary (Hessian–Vector Products):**  
> Neither `mml-book.pdf` nor `pml1.pdf` derives or covers Hessian–vector products (`HVPs`, forward-over-reverse $\nabla^2 f(x)v$). Any HVP mechanics belong to external DL/autodiff documentation, not these two books.

---

## 4. Deep Propagation Pathologies, Residual Paths, Regularization, and Shards (`Murphy pp. 476–488`)

1. **Why layerwise spectral radii fail across changing Jacobians (Reader counterexample):**  
   `Murphy p. 477` illustrates vanishing/exploding gradients using powers of a fixed matrix ($\rho(J)^L$). Across distinct depthwise Jacobians $J_L \cdots J_1$, **individual spectral radii do not bound the product**:
   $$
   J_1 = \begin{bmatrix} 0 & 2 \\ 0 & 0 \end{bmatrix}, \quad J_2 = \begin{bmatrix} 0 & 0 \\ 2 & 0 \end{bmatrix} \implies \rho(J_1) = \rho(J_2) = 0, \quad \text{yet } J_1 J_2 = \begin{bmatrix} 4 & 0 \\ 0 & 0 \end{bmatrix}
   $$
   amplifies the first coordinate by $4^k$ over $k$ alternating pairs even though both single-layer Jacobians are nilpotent! Bounding non-stationary deep propagation requires analyzing the **ordered product** or **operator norms** $\|J_L \cdots J_1\|_2 \le \prod_l \|J_l\|_2$.
2. **Residual blocks (`Murphy pp. 480–483`):** For $y = x + F(x)$, Jacobian $I + J_F$ supplies a direct identity gradient path, though negative eigenvalues in $J_F$ can still cancel directions or $\|I+J_F\|$ can amplify without proper scaling/normalization.
3. **Initialization, SGD-vs.-Adam weight decay, dropout, and sharded reduction (`Murphy pp. 483–488`):**
   - **Glorot initialization (`p. 483`):** Balances forward fan-in and backward fan-out variance assuming centered independent weights and linear activation second moments.
   - **L2 penalty vs. decoupled weight decay:** Minimizing $L(w) + \frac{\lambda}{2}\|w\|_2^2$ under plain SGD yields $(1 - \eta\lambda)w - \eta\nabla L(w)$; under adaptive preconditioners (Adam/RMSProp), dividing the $\lambda w$ gradient term by adaptive second-moment estimates breaks exact multiplicative weight decay unless decoupled (`AdamW`).
   - **Dropout (`pp. 485–488`):** Weight scaling matches pre-activation expectations exactly at test time, whereas Monte Carlo mask averaging over predictions differs after nonlinearities.
   - **Data-parallel gradient averaging (`p. 484`):** Across two shards of sizes $n_1, n_2$ with local mean gradients $g_1, g_2$, the global empirical mean gradient is $\frac{n_1 g_1 + n_2 g_2}{n_1 + n_2}$—unweighted $\frac{1}{2}(g_1+g_2)$ disagrees whenever $n_1 \ne n_2$ (assuming identical parameters and batch-independent per-example losses).

## Sources

- **Pages:** Mathematics for Machine Learning, mml-book.pdf, [pdf pp. 158–174](obsidian://learningos-material?sha256=3f87b70c64a35d30ec4e565b4d5cfd18fe913002d3b3bed44691c7d0838911bc&page=158)
- **Also used:** Probabilistic Machine Learning, pml1.pdf, pdf pp. 301–302, 468–488; AML lecture slides
- **Checked:** the pages exist
- **History:** Canonical synthesis prepared by the agent from MML, Murphy and the AML slides; not yet Aram's synthesis.

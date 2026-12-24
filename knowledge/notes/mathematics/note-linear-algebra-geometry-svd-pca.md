---
id: note-linear-algebra-geometry-svd-pca
type: note
role: synthesis
title: Linear Algebra, Geometry, SVD, and PCA
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-linear-algebra
- concept-variance
- concept-linear-regression
- concept-normal-equation
- concept-regularization
- concept-singular-value-decomposition
- concept-principal-component-analysis
sources:
- source-mml
contexts:
- workspace-m2-exam-prep
- workspace-aml-exam-prep
---

# Linear Algebra, Geometry, SVD, and PCA

- **Shows:** Orthogonal and affine projections, constructive SVD via Gram matrices, low-rank approximation and PCA variance and reconstruction optimality.
- **Needs:** linear algebra: matrices, eigenvalue decomposition, orthogonality and rank.
- **Leaves out:** numerical algorithms for computing SVD or PCA and applications beyond the cited MML pages.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis** (`note-linear-algebra-geometry-svd-pca`, `role: synthesis`, contexts `[workspace-m2-exam-prep, workspace-aml-exam-prep]`).  
> **Primary source:** `source-mml` (`mml-book.pdf`, physical `PDF = printed + 6`: pp. 96–97, 124–138, 333–338). Cross-links `note-regression-sad-aml-islp-bridge` (normal equation, rank deficiency, and pseudoinverse $X^+$) and `note-large-scale-ml-systems-mechanisms-calculations` (low-rank weight compression).

This note formalizes the geometric chain connecting orthogonal/affine subspace projection, constructive Gram-eigenpair SVD, the Eckart–Young–Mirsky rank-$k$ optimality theorem, and PCA variance maximization.

---

## 1. Orthogonal and Affine Projections (`MML PDF pp. 96–97, 333–336`)

Given a $k$-dimensional subspace $U = \mathrm{span}(B) \subset \mathbb{R}^d$ with orthonormal basis columns $B \in \mathbb{R}^{d \times k}$ ($B^\top B = I_k$), the closest point $\pi_U(x) = Bz$ minimizes $\|x - Bz\|_2^2$:
$$
\nabla_z \|x - Bz\|_2^2 = -2B^\top(x - Bz) = 0 \implies z = (B^\top B)^{-1} B^\top x = B^\top x, \qquad \pi_U(x) = BB^\top x.
$$
- **Properties:** $P_U = BB^\top$ is symmetric ($P_U^\top = P_U$), idempotent ($P_U^2 = BB^\top BB^\top = BB^\top = P_U$), and leaves the residual orthogonal to the subspace: $B^\top(x - BB^\top x) = B^\top x - (B^\top B)B^\top x = 0$.
- **Affine subspace translation (`Eq. 3.72–3.73`, PDF p. 96):** For $L = x_0 + U$, translate the query by $-x_0$, project into the direction space $U$, then translate back:
  $$
  \pi_L(x) = x_0 + BB^\top(x - x_0), \qquad \|x - \pi_L(x)\|_2 = \|(x - x_0) - BB^\top(x - x_0)\|_2.
  $$
  If $B$ has full column rank $k$ without orthonormal columns, solve the symmetric positive-definite Gram system $(B^\top B)z = B^\top(x - x_0)$ before reconstructing $x_0 + Bz$. A linearly dependent spanning set yields nonunique coordinate vectors $z$ even though the orthogonal projection point $\pi_L(x)$ in ambient space remains unique.
- **Worked check (`MML` coordinate check):** With $a = (1,0)^\top$, $b = (1,1)^\top/\sqrt{2}$, and $x = (3,1)^\top$, $x - a = (2,1)^\top$, coordinate $z = b^\top(x-a) = 3/\sqrt{2}$, reconstruction $\pi_L(x) = a + zb = (2.5, 1.5)^\top$, and residual $x - \pi_L(x) = (0.5, -0.5)^\top$ satisfies $b^\top(x - \pi_L(x)) = 0$.

---

## 2. Gram Matrices, Constructive SVD, and the Spectral-Theorem Caveat (`MML PDF pp. 124–133`)

For any rectangular matrix $A \in \mathbb{R}^{m \times n}$ of rank $r \le \min(m, n)$, the Singular Value Decomposition (`Theorem 4.22`, Eq. 4.64, PDF p. 125) factors $A = U\Sigma V^\top$ with orthogonal $U \in \mathbb{R}^{m \times m}$, orthogonal $V \in \mathbb{R}^{n \times n}$, and zero-padded diagonal $\Sigma \in \mathbb{R}^{m \times n}$ carrying $\sigma_1 \ge \dots \ge \sigma_r > 0$.

### Constructive Derivation from $A^\top A$ (`PDF pp. 130–131`)

1. Diagonalize the symmetric positive-semidefinite Gram matrix $A^\top A \in \mathbb{R}^{n \times n}$ (Spectral Theorem): obtain orthonormal eigenvectors $v_1,\dots,v_n$ (columns of $V$) and eigenvalues $\lambda_1 \ge \dots \ge \lambda_r > 0 = \lambda_{r+1} = \dots = \lambda_n$.
2. Define $\sigma_i = \sqrt{\lambda_i}$ for $i = 1,\dots,r$ and normalize images $u_i := \frac{Av_i}{\sigma_i}$:
   $$
   (Av_i)^\top (Av_j) = v_i^\top (A^\top A) v_j = \lambda_j v_i^\top v_j = \lambda_j \delta_{ij},
   $$
   showing $\{u_1,\dots,u_r\}$ is an orthonormal set in $\mathbb{R}^m$ with $Av_i = \sigma_i u_i$.
3. Zero eigenvalues ($\lambda_i = 0$ for $i > r$) satisfy $\|Av_i\|_2^2 = v_i^\top A^\top A v_i = 0 \implies Av_i = 0$, supplying an orthonormal basis of $\ker(A)$. Complete $\{u_1,\dots,u_r\}$ independently to an orthonormal basis of $\mathbb{R}^m$ (`Gram-Schmidt`).
4. **Worked computation (`Example 4.13`, PDF p. 131):** For
   $$
   A = \begin{bmatrix} 1 & 0 & 1 \\ -2 & 1 & 0 \end{bmatrix}, \qquad A^\top A = \begin{bmatrix} 5 & -2 & 1 \\ -2 & 1 & 0 \\ 1 & 0 & 1 \end{bmatrix},
   $$
   the Gram eigenvalues are $6, 1, 0$, yielding singular values $\sigma_1 = \sqrt{6}$, $\sigma_2 = 1$, and right-null direction $v_3 = \frac{1}{\sqrt{6}}(-1,-2,1)^\top$ mapped to $0$.

> [!WARNING]
> **Verified Source Qualification (Symmetric EVD vs. SVD, `mml-book.pdf` PDF p. 133):**  
> Page 133 states *"For symmetric matrices $A \in \mathbb{R}^{n \times n}$, the eigenvalue decomposition and the SVD are one and the same, which follows from the spectral theorem 4.15."* Strictly, equality $\Sigma = D$ with identical left and right matrices ($U = V$) requires $A$ to be **symmetric positive semidefinite ($A \succeq 0$)**. For $A = \operatorname{diag}(2, -1)$, EVD eigenvalues are $2, -1$, whereas SVD requires nonnegative singular values $\sigma_1 = 2, \sigma_2 = 1$; the minus sign is absorbed into one singular vector ($u_2 = -v_2$).

---

## 3. Low-Rank Approximation Optimality (Eckart–Young–Mirsky) (`MML PDF pp. 133–138`)

Truncating $A = \sum_{i=1}^r \sigma_i u_i v_i^\top$ after $k < r$ terms produces the best rank-$k$ approximation $\hat{A}_k = \sum_{i=1}^k \sigma_i u_i v_i^\top$:

- **Optimality Proof (`Theorem 4.25`, PDF p. 138):** Suppose some $B \in \mathbb{R}^{m \times n}$ has $\operatorname{rank}(B) \le k$, achieving better spectral-norm error $\|A - B\|_2 < \|A - \hat{A}_k\|_2 = \sigma_{k+1}$. By rank–nullity, $\dim\ker(B) \ge n - k$. Since $\mathrm{span}(v_1,\dots,v_{k+1})$ has dimension $k+1$ and $(n - k) + (k + 1) > n$, the intersection $\ker(B) \cap \mathrm{span}(v_1,\dots,v_{k+1})$ contains a unit vector $x = \sum_{i=1}^{k+1} c_i v_i$ ($\sum c_i^2 = 1$). Then $Bx = 0$, so:
  $$
  \|A - B\|_2^2 \ge \|(A - B)x\|_2^2 = \|Ax\|_2^2 = \left\|\sum_{i=1}^{k+1} \sigma_i c_i u_i\right\|_2^2 = \sum_{i=1}^{k+1} \sigma_i^2 c_i^2 \ge \sigma_{k+1}^2 \sum_{i=1}^{k+1} c_i^2 = \sigma_{k+1}^2,
  $$
  contradicting $\|A - B\|_2 < \sigma_{k+1}$.
- **Parameter Count and Cross-Domain Compression Bridge:** Storing dense $A \in \mathbb{R}^{m\times n}$ takes $mn$ floats; separated rank-$k$ SVD factors take $k(m + n + 1)$ (e.g., MML's Stonehenge image drops from $2{,}735{,}120$ scalars to $16{,}715$ at $k=5$). In neural-network linear layers (`note-large-scale-ml-systems-mechanisms-calculations` §6), replacing a weight matrix $W$ with rank-$k$ factors $U_k \Sigma_k V_k^\top$ bounds single-layer output perturbation on any input $x$ by $\|(W - \hat{W}_k)x\|_2 \le \sigma_{k+1}\|x\|_2$, while end-to-end accuracy and wall-clock speedup depend on activation nonlinearities and hardware GEMM/kernel efficiency.

---

## 4. PCA: Maximum Retained Variance Equals Minimum Discarded Reconstruction Error (`MML PDF pp. 333–338`)

Let centered data samples $x_1,\dots,x_N \in \mathbb{R}^D$ have covariance $S = \frac{1}{N}\sum_{n=1}^N x_n x_n^\top$. Let $B \in \mathbb{R}^{D\times M}$ be an orthonormal basis for the principal subspace $U$, and let $C \in \mathbb{R}^{D\times(D-M)}$ complete $[B \;\mid\; C]$ to an orthonormal basis of $\mathbb{R}^D$ ($BB^\top + CC^\top = I_D$).

1. **Error = discarded variance (`PDF pp. 334–337`):** The orthogonal projection residual $x_n - BB^\top x_n = CC^\top x_n$ satisfies:
   $$
   J_M = \frac{1}{N}\sum_{n=1}^N \|(I_D - BB^\top)x_n\|_2^2 = \frac{1}{N}\sum_{n=1}^N x_n^\top CC^\top x_n = \operatorname{tr}(C^\top S C) = \operatorname{tr}(S) - \operatorname{tr}(B^\top S B).
   $$
   Hence minimizing average squared reconstruction error $J_M$ is **mathematically equivalent** to maximizing retained projected variance $\operatorname{tr}(B^\top S B)$.
2. **Eigenbasis weight optimality check:** Diagonalizing $S = \sum_{i=1}^D \lambda_i v_i v_i^\top$ ($\lambda_1 \ge \dots \ge \lambda_D \ge 0$), write:
   $$
   \operatorname{tr}(B^\top S B) = \sum_{i=1}^D \lambda_i w_i, \qquad w_i := \|B^\top v_i\|_2^2 \in [0, 1], \qquad \sum_{i=1}^D w_i = \operatorname{tr}(B^\top B) = M.
   $$
   Any choice of $M$ orthonormal columns assigns weight at most $1$ to each $\lambda_i$ with total weight $M$; putting $w_1 = \dots = w_M = 1$ via top-$M$ eigenvectors maximizes retained variance at $\sum_{i=1}^M \lambda_i$ and leaves exact minimum discarded residual $J_M = \sum_{i=M+1}^D \lambda_i$.
   - **Tied eigenvalues & subspace nonuniqueness:** If $\lambda_M = \lambda_{M+1}$, any $M$-dimensional choice inside the eigenspace at the cutoff attains the same objective, so the principal subspace is nonunique.
   - **SVD vs. EVD link:** Stacking centered rows into $X \in \mathbb{R}^{N\times D}$ gives $S = \frac{1}{N}X^\top X$: right-singular vectors of $X$ are eigenvectors of $S$, and $\lambda_i = \sigma_i(X)^2 / N$.
3. **Unsupervised limitation (`MNIST 0 vs. 1`, PDF p. 338):** PCA chooses high-variance directions without observing labels $y$; low-variance directions discarded by truncation can carry decisive class-separating signal. Always validate dimensionality reduction against the downstream predictive objective.

## Sources

- **Pages:** Mathematics for Machine Learning, mml-book.pdf, [pdf pp. 96–97, 124–138, 333–338](obsidian://learningos-material?sha256=3f87b70c64a35d30ec4e565b4d5cfd18fe913002d3b3bed44691c7d0838911bc&page=96)
- **Also used:** nothing else
- **Checked:** the pages exist
- **History:** Canonical synthesis prepared by the agent from MML; not yet Aram's synthesis.

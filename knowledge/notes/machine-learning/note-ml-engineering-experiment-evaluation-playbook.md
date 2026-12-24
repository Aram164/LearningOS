---
id: note-ml-engineering-experiment-evaluation-playbook
type: note
role: synthesis
title: ML Engineering Experiment and Evaluation Playbook
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-ml-lifecycle
- concept-sampling-bias
- concept-cross-validation
- concept-feature-scaling
- concept-classification-metrics
- concept-simpsons-paradox
- concept-hypothesis-testing
- concept-multiple-testing
- concept-conditional-probability
- concept-expected-value
- concept-curse-of-dimensionality
- concept-data-provenance
- concept-ml-fairness-explainability
- concept-model-serving
- concept-regularization
- concept-cross-entropy
- concept-variance
- concept-bootstrap
- concept-central-limit-theorem
- concept-normal-distribution
- concept-bayes-theorem
- concept-data-leakage
- concept-distribution-shift
- concept-model-calibration
- concept-class-imbalance
- concept-online-experimentation
- concept-autonomous-mle-agent
- concept-validation-search-overfitting
sources:
- source-huyen-dmls
- source-kleppmann-ddia
- source-mlsysbook-vol2
- source-sad-ss26-lectures
- source-islp
- source-dekking-mips
- source-blitzstein-hwang
- source-tripod-ai
- source-probast-ai
- source-claim-2024
- source-aira-paper
contexts:
- workspace-thesis-mle-medical
---

# ML Engineering Experiment and Evaluation Playbook

- **Shows:** Leakage-free dataset construction, class imbalance, offline and online evaluation, calibration, slice analysis and distribution-shift diagnosis for ML engineering.
- **Needs:** basic ML experimentation, probability and the statistical foundations cited in the note.
- **Leaves out:** a specific product incident review or full code implementation; it stays an operational reference.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

> **Canonical synthesis candidate** (`note-ml-engineering-experiment-evaluation-playbook`, target path `knowledge/notes/machine-learning/note-ml-engineering-experiment-evaluation-playbook.md`, `role: synthesis`, workspace `workspace-thesis-mle-medical`).  
> **Primary sources:** `source-huyen-dmls` (Ch. 4, 5, 6, 8, 9), `source-kleppmann-ddia` (`pdf pp. 498–499`), `source-mlsysbook-vol2` (`pdf pp. 210, 765`), and existing LearningOS statistical foundations (`note-sad-probability-inference-deep-plan`, `note-sad-l10-testing-discipline-pp056-065`, `note-sad-l10-islp-fwer-fdr-pp571-581`, `note-sad-l10-2025-bonferroni-pp043-045`).

This playbook consolidates durable methodology for constructing leakage-free datasets, training under severe class imbalance, designing unbiased offline and online evaluations, and diagnosing distribution shifts. It is structured as an operational reference for autonomous ML engineering (MLE) agents (`AIDE`, `MLE-bench`, `ReX-MLE`) and medical prediction benchmarks (`TRIPOD+AI`; companion to `note-bachelor-thesis-medical-mle-exploration`).

---

## 1. Sampling, Labeling Constraints, and Dataset Construction

Dataset construction determines what distribution the empirical objective actually optimizes before a single gradient step is taken.

| Regime / Method | Mechanism & Condition | Failure Mode / Constraint | Source Anchor |
|---|---|---|---|
| **Nonprobability sampling** (convenience, snowball, judgment, quota) | Selects available or network-linked instances without known inclusion probabilities | Severe selection bias (LMs trained on Wikipedia/Reddit/Common Crawl, reviews from online vocal subsets, AV datasets skewed to sunny Phoenix/Bay Area); acceptable only to bootstrap initial prototypes | `Huyen p. 115` (`card-e3b542b0350a4c24-p115-115`) |
| **Simple random sampling** | Uniform inclusion probability across population | Drops ultra-rare classes (e.g., `0.01%` pathology under a `1%` subsample), misleading models into zero minority support | `Huyen p. 116` (`card-e3b542b0350a4c24-p116-116`) |
| **Stratified sampling** | Partition into disjoint strata and sample proportionally/equally within each | Breaks cleanly on **multilabel** tasks where single instances belong to multiple overlapping strata | `Huyen p. 116` (`card-e3b542b0350a4c24-p116-116`) |
| **Weighted sampling vs. sample weights** | Weighted sampling draws instances with probability $\propto w_i$ (`random.choices`); sample weights scale per-example loss terms | Both shift effective decision boundaries (`Fig 4-1`), e.g., upweighting red instances `3x` to map a `25%/75%` collected dataset back to a `50%/50%` target prior | `Huyen pp. 116–117` (`card-e3b542b0350a4c24-p116-116`, `p117-117`) |
| **Reservoir sampling** | Maintain $k$-element reservoir: insert items $1..k$; for each stream item $n > k$, draw $i \sim \text{Unif}\{1,\dots,n\}$ and overwrite slot $i$ if $i \le k$ | Exact uniform inclusion probability $k/n$ at any arbitrary stopping time without fitting an unbounded stream in memory (`Fig 4-2`) | `Huyen p. 117` (`card-e3b542b0350a4c24-p117-117`) |
| **Importance sampling** | Estimate $\mathbb{E}_P[x]$ via proposal $Q$: $\mathbb{E}_P[x] = \sum_x P(x)x = \mathbb{E}_Q\!\left[x\,\frac{P(x)}{Q(x)}\right]$ | Requires absolute continuity / **support condition $Q(x) > 0$ whenever $P(x) \neq 0$**; extreme ratios $P(x)/Q(x)$ cause high estimator variance (used in off-policy RL policy evaluation) | `Huyen p. 118` (`card-e3b542b0350a4c24-p118-118`) |

### Active Learning and Medical Labeling Reality

- **Active learning (`Huyen p. 132`, `Fig 4-7`):** Selecting high-uncertainty / committee-disagreement / high-gradient-reduction instances achieves higher accuracy per label (`90%` vs `70%` random with 30 labels on a 400-point two-Gaussian toy distribution), applicable across pool-based, stream-based, and query-synthesis regimes.
- **Labeling bottlenecks (`Huyen p. 118`):** Hand-labeling clinical tasks collides with three structural walls: (1) **expert scarcity** (board-certified radiologists rather than 15-minute crowd workers), (2) **privacy barriers** prohibiting third-party export of medical/financial records, and (3) **annotation latency** (`400x` duration for phonetic speech transcription; nearly 1 year in a cited lung-cancer CT labeling study).

---

## 2. Data Leakage Taxonomy and Prevention Protocol

Data leakage occurs whenever information from evaluation splits—or artifacts correlated with the label only inside the acquisition environment—enters training features, preprocessing statistics, or hyperparameter choices (`Huyen pp. 173–175`).

| Leakage Class | Exact Mechanism | Concrete Failure Case | Mandatory Safeguard | Anchor |
|---|---|---|---|---|
| **1. Temporal split leakage** | Random train/val/test splitting on time-correlated events | Market-wide stock co-movements (`90%` tech down today) or artist death click spikes let future samples sit in train | Split chronologically (`Fig 5-7`: e.g., weeks 1–4 train, week 5 val/test) | `Huyen p. 173` (`card-e3b542b0350a4c24-p173-173`) |
| **2. Pre-split feature scaling** | Computing global mean/variance across the whole dataset before splitting | Leaks test-set distribution statistics into training normalizers | Split **before** scaling (and ideally before EDA); fit scalers exclusively on train | `Huyen p. 173` (`card-e3b542b0350a4c24-p173-173`) |
| **3. Pre-split imputation** | Filling missing values with global column mean/median | Leaks held-out feature summary values into imputed training rows | Fit imputers strictly on train fold; wrap inside `sklearn` / DataOp DAG pipelines | `Huyen p. 174` (`card-e3b542b0350a4c24-p174-174`) |
| **4. Cross-split duplicates** | Exact or near-duplicate images/records span train and test after naive splitting or pre-split oversampling | `3.3%` test overlap in CIFAR-10, `10%` in CIFAR-100; merged COVID-19 datasets containing nested copies of subsets | Deduplicate **both before and after** splitting; apply oversampling strictly post-split on train only | `Huyen p. 174` (`card-e3b542b0350a4c24-p174-174`) |
| **5. Patient / group-level leakage** | Correlated observations from the same entity/subject fall in both train and test | Two lung CT scans of the same patient taken one week apart assigned to train and test; object-detection video frames ms apart | **Group-aware splitting** keyed on patient / subject / episode ID | `Huyen p. 174` (`card-e3b542b0350a4c24-p174-174`) |
| **6. Data-generation-process leakage** | Model exploits capture instrumentation, institutional routing, or metadata correlated with label severity | Hospital A vs Hospital B CT scanner resolution or acquisition device leaks cancer diagnosis; model collapses on external hospitals | Track acquisition metadata (`data-provenance`), audit hospital/scanner slices separately, normalize cross-source inputs, and inspect with clinicians | `Huyen p. 174` (`card-e3b542b0350a4c24-p174-174`) |
| **7. Point-in-time feature leakage** | Feature table mutates in place; training replays join against current state instead of state at event timestamp $t$ | Historical backfill reads post-event user/profile attributes (`10` future clicks included) | **Slowly Changing Dimensions (SCD) version IDs** (disable log compaction on feature history) + immutable versioned DAG artifacts | `DDIA p. 498` (`card-3480da3ae9a35306-p498-499`); `Vol 2 pp. 210, 765` |

### Leakage Detection and Feature Discipline (`Huyen p. 175`)

1. **Univariate and joint correlation audits:** Individually benign columns can leak jointly (e.g., `start_date` and `end_date` separately look weak, yet jointly encode employee tenure directly).
2. **Targeted offline ablations:** Drop suspected features or feature groups and measure delta; investigate any single new feature causing an unexpectedly large score jump—either it is extraordinarily informative or it leaks the target.
3. **Strict test-split quarantine:** Never touch the final test split for EDA, feature ideation, or hyperparameter selection. Reserve it solely for final frozen evaluation (`note-bachelor-thesis-medical-mle-exploration`).
4. **Why "just throw all features in with L1 regularization" fails in production:** Excess features (1) widen the leakage surface, (2) increase overfitting risk, (3) bloat serving memory, (4) add online feature-extraction latency, and (5) create pipeline maintenance debt (`Huyen p. 175`).

---

## 3. Class Imbalance and Asymmetric Decision Costs

Real-world classification and medical screening tasks are overwhelmingly imbalanced (e.g., `0.01%` cancerous lung X-rays, `$0.068` per `$100` fraud, bounding-box object proposals) or exhibit heavy-tailed regression skew (`95th`-percentile healthcare bills; `Huyen pp. 132–133`).

### Why Standard Empirical Risk Minimization Fails (`Huyen p. 133`, `Fig 4-8`)

1. **Scarce minority signal:** Very few positive examples turn representation learning into few-shot or zero-shot learning (or zero representation if subsampled carelessly).
2. **Majority-heuristic local trap:** Predicting always-negative yields `99.99%` accuracy on `0.01%` cancer prevalence; local stochastic perturbations away from this trivial attractor initially *worsen* unweighted accuracy.
3. **Asymmetric error costs:** A false negative on a malignant X-ray carries vastly higher clinical harm than a false positive on a healthy X-ray; unweighted cross-entropy treats both errors symmetrically.

*(Distinguish **inherent domain imbalance** from **sampling-induced imbalance**, such as company mail servers filtering out most spam before dataset export; `Huyen p. 133`.)*

### Remedies, Constraints, and Mathematical Formulations

| Lever | Exact Mechanism & Equation | Valid Scope / Failure Mode | Anchor |
|---|---|---|---|
| **Metric choice: PR over ROC** | ROC (`TPR` vs `FPR`, `Fig 4-9`) keeps `FPR` deceptively low when True Negatives dominate; Precision-Recall (`PPV` vs `TPR`) scales directly with positive false positives | **Davis & Goadrich recommendation:** prefer Precision-Recall curves under heavy skew | `Huyen p. 145` (`card-e3b542b0350a4c24-p145-145`) |
| **Data-level resampling** | Undersampling majority; oversampling minority (`Fig 4-10`); **Tomek links** remove majority-side members of close opposite-class pairs; **SMOTE** synthesizes convex combinations along $k$-NN minority segments | **Critical constraints (`p. 146`):** Tomek links can erase true decision-boundary structure; SMOTE/Tomek/Near-Miss are proven only in **low dimensions** and fail in high-dimensional deep feature spaces; **never evaluate validation/test metrics on resampled data** (distribution overfitting); oversampling alters output base rates/calibration | `Huyen pp. 145–146` (`card-e3b542b0350a4c24-p145-145`, `p146-146`) |
| **Two-phase & dynamic sampling** | Pretrain on balanced batches to learn minority representations, then fine-tune on the true imbalanced distribution (`p. 146`) | Preserves minority representation without corrupting final predicted prior probabilities | `Huyen p. 146` (`card-e3b542b0350a4c24-p146-146`) |
| **Elkan cost-sensitive loss** | Define class cost matrix $C_{ij}$ (`Table 4-8`, e.g. $C_{10} = 2 C_{01}$): $$L(x;\theta) = \sum_j C_{ij}\, P(j \mid x;\theta)$$ for instance $x$ of true class $i$ | Directly encodes clinical/business FN vs FP asymmetry; bottleneck is manual authoring of $C_{ij}$ per task and scale | `Huyen p. 147` (`card-e3b542b0350a4c24-p147-147`) |
| **Class-balanced loss** | Weight class $i$ inversely by count ($W_i = N / N_i$) or by effective number of samples accounting for sample overlap: $$L(x;\theta) = W_i \sum_j P(j \mid x;\theta)\,\text{Loss}(x,j)$$ | Avoids manual cost matrices; can over-amplify noisy/mislabeled rare points | `Huyen p. 148` (`card-e3b542b0350a4c24-p148-148`) |
| **Focal loss (`Lin et al.`)** | Down-weights well-classified easy instances ($\text{high } p_t$) via modulating factor so gradient mass concentrates on hard misclassified instances (`Fig 4-11`) | Superior convergence over standard CE in dense imbalanced detection; pair with calibration check if probabilities are consumed directly | `Huyen p. 148` (`card-e3b542b0350a4c24-p148-148`) |

---

## 4. Offline Evaluation: Calibration, Behavioral Tests, and Slice Paradoxes

Aggregate accuracy/AUROC on an overall validation set is necessary but far from sufficient—especially for clinical decision support and autonomous MLE agents (`Huyen pp. 205–211`, `TRIPOD+AI`).

### Behavioral Tests Beyond Scalar Metrics (`Huyen pp. 205–207`)

1. **Baselines and "Good vs. Useful" (`p. 205`):** Compare against human experts, simple heuristics, and prior production models; verify latency/trust/interpretability constraints (autonomous driving vs. low-stakes autocomplete).
2. **Perturbation tests (`pp. 205–206`):** Inject realistic input noise—motivated by the COVID-19 cough detection failure where models trained on clean hospital audio degraded on noisy smartphone recordings.
3. **Invariance tests (`p. 206`):** Flip protected attributes (e.g., race in the Berkeley mortgage bias study) and verify prediction invariance.
4. **Directional expectation tests (`p. 206`):** Verify monotonic clinical/domain behavior (e.g., increasing house lot size should not reduce predicted price).
5. **Model Calibration (`pp. 206–207`, `Fig 6-11`):**
   - *Distinction from ranking metrics:* A classifier preserving exact pairwise ranking (`AUROC`) can still be severely miscalibrated (e.g., predicting `0.10` click/disease risk when empirical rate is `0.05`).
   - *Measurement & adjustment:* Empirical reliability plots (`calibration_curve` binning predicted probability $X$ vs observed positive fraction $Y$, target $X = Y$); models directly minimizing log-loss (e.g., logistic regression, `Fig 6-11`) are natively better calibrated than margin/tree methods; post-hoc **Platt scaling** (`CalibratedClassifierCV`) recalibrates uncalibrated scores on a held-out calibration split.
   - *Sample-level abstention (`p. 207`):* Threshold individual prediction confidence to route ambiguous medical/high-stakes predictions to human clinicians or request more signal instead of emitting low-confidence errors.

### Slice-Based Evaluation and Simpson's Paradox (`Huyen pp. 208–211`)

Coarse aggregate evaluation creates three documented failure modes:
1. **Masking minority failures (`p. 208`, `Table 6-3`):** On a `90% / 10%` majority/minority split, Model A (`98%` majority, `80%` minority $\implies$ `96.2%` overall) outscores Model B (`95%` majority, `95%` minority $\implies$ `95.0%` overall) while hiding a `15`-point minority deficit.
2. **Ignoring unequally critical slices (`p. 210`):** Mixing paid vs free users or high-risk ICU vs routine outpatient slices hides high-impact failures.
3. **Simpson's Paradox (`pp. 210–211`, `Table 6-4`, citing Charig et al.'s 1986 kidney-stone treatment trial; links `note-sad-l02-descriptive-basics`):** Unbalanced subgroup sample sizes reverse pooled model rankings even though one model strictly dominates every individual slice:

| Slice | Model A | Model B | Per-Slice Winner |
|---|---|---|---|
| **Group A** | **93%** (`81 / 87`) | `87%` (`234 / 270`) | **Model A** (`+6 pp`) |
| **Group B** | **73%** (`192 / 263`) | `69%` (`55 / 80`) | **Model A** (`+4 pp`) |
| **Overall (Pooled)** | `78%` (`273 / 350`) | **83%** (`289 / 350`) | **Model B** (`+5 pp` — reversal!) |

*Mechanism:* Model A is evaluated predominantly on harder Group B cases (`263/350`), while Model B is evaluated predominantly on easier Group A cases (`270/350`). Without slice stratification, benchmark leaderboards select the strictly inferior model on every patient stratum.

---

## 5. Experimental Discipline, Versioning, and Baseline Fairness

Lessons for benchmarking ML systems and autonomous agents (`Huyen pp. 180–183, 191`):

- **Multi-axis selection (`p. 181`):** Classical algorithms (GBDTs, logistic regression, matrix factorization, $k$-means features) remain competitive and frequently pair in hybrids with neural representations (e.g., frozen transformer embeddings feeding linear heads) once label cost, compute budget, latency, and explainability are weighed alongside accuracy.
- **Six selection pitfalls (`pp. 182–183`):**
  1. *Avoid the SOTA trap:* Academic leaderboard winners routinely ignore inference latency, deployment cost, and domain mismatch.
  2. *Simple baseline first:* Verify train-serve consistency and pipeline plumbing with simple models before adding complexity; separate *low architectural complexity* from *low engineering startup effort* (e.g., pretrained BERT).
  3. *Equalize experiment budgets (`p. 182`):* Spending 50 tuning trials on Architecture A and 5 on Architecture B measures human/budget bias rather than model merit—an essential validity check when comparing `AIDE` vs human/baseline workflows.
  4. *Present vs. future trajectory (`p. 183`, `Fig 6-1`):* Compare learning curves across dataset scales and update cadences (an online-updated neural network overtook an offline-winning collaborative filter within two weeks).
  5. *Cost asymmetry alignment:* Match objective/threshold selection to asymmetric FP vs FN harms.
- **Experiment tracking & data versioning limits (`p. 191`):** ML artifacts combine code, weights, data snapshots, and runtime environment (`concept-data-provenance`). Git-style versioning breaks for data because: (1) large binary tables resist line-by-line diffs and local cloning (tools like `DVC` track directory checksums and file add/remove manifests), (2) dataset merges are non-associative (merging dataset versions $X$ and $Y$ yields $Z$, which matches neither Model A nor Model B), (3) legal right-to-be-forgotten mandates (`GDPR`) prohibit restoring deleted user data slices, and (4) framework/hardware nondeterminism still prevents bit-exact replication unless seed/runtime environment are pinned.

---

## 6. Production Testing Protocols and Statistical Audit

| Method | Mechanism | Key Advantage | Key Risk / Limitation | Anchor |
|---|---|---|---|---|
| **Shadow deployment** | Run candidate in parallel on live traffic; log predictions, serve only incumbent | Zero user-facing prediction risk for verifying latency, schemas, and failures | Roughly **`2x` inference compute cost**; cannot measure user behavioral feedback to candidate predictions | `Huyen p. 314` (`card-e3b542b0350a4c24-p314-314`) |
| **Randomized A/B testing** | Route randomized user/entity buckets across variants $A, B, \dots$ and run two-sample hypothesis test | Isolates causal online metric lift under shared live traffic | Requires true randomization (avoid phone-vs-desktop routing confounders) and independence; breaks under **network interference** (e.g., rideshare pricing affecting shared driver supply $\to$ mitigate via **day-A / day-B switchback alternation**) | `Huyen pp. 315–316` (`card-e3b542b0350a4c24-p315-315`, `p316-316`) |
| **Canary release** | Progressive rollout: deploy canary $\to$ route small low-risk slice $\to$ monitor SLOs $\to$ ramp or auto-rollback | Bounds blast radius; **does not require randomized routing** (can start in a low-risk geography/market) | Confounded for causal performance attribution unless randomized | `Huyen p. 317` (`card-e3b542b0350a4c24-p317-317`) |
| **Interleaving (`Joachims 2002`)** | Present every user an interleaved blend of Model A & B rankings (`Fig 9-6`) and score click preference | Controls inter-user variance $\implies$ achieves sensitivity with far smaller $N$ than A/B (validated at Netflix) | Measures short-term immediate clicks, which do not automatically translate to long-horizon retention | `Huyen p. 318` (`card-e3b542b0350a4c24-p318-318`) |

### Explicit Statistical Audit: Correcting the Huyen `p. 316` Caveat

> **Reported Source Error (`designing-ml-systems.pdf` `p. 316` verbatim check):**  
> Huyen writes: *"get the result that model A is better than model B with the p-value of p = 0.05 or 5%, and we define statistical significance as p ≤ 0.5. This means that if we run the same A/B testing experiment multiple times, (100 – 5 =) 95% of the time, we'll get the result that A is better than B, and the other 5% of the time, B is better than A."*

Cross-checking against LearningOS's statistical foundations (`note-sad-probability-inference-deep-plan`, `note-sad-l10-testing-discipline-pp056-065`, `note-sad-l10-islp-fwer-fdr-pp571-581`) isolates **four distinct defects** to guard against in experimental protocols:

1. **Typographic significance threshold:** `p <= 0.5` on `p. 316` is a typo for $\alpha = 0.05$.
2. **Replication / posterior probability fallacy:** A frequentist $p$-value is **not** $P(B \ge A \mid \text{data})$, and $1 - p$ is **not** the replication probability across repeated runs (`95%` vs `5%`). By definition (`note-sad-probability-inference-deep-plan`),
   $$p = P\!\left(\text{statistic at least as extreme as observed} \;\middle|\; H_0\right).$$
   Repeated-experiment replication probability depends on the true effect size $\Delta$ and **statistical power** $1 - \beta = P(\text{reject } H_0 \mid H_1(\Delta))$, where $\beta$ is the Type II error rate—never $1 - p$.
3. **"Practical equivalence" requires power analysis (`p. 316` second claim):** Huyen notes that non-significant results on large $N$ may mean models differ negligibly. Strictly, failing to reject $H_0$ ($p > \alpha$) only justifies treating A and B as practically equivalent when the experiment had **high pre-computed statistical power ($1 - \beta$, e.g., $\ge 80\%$)** for the Minimum Detectable Effect ($\text{MDE}$) of business/clinical interest (or via an equivalence confidence interval / TOST test)—otherwise an underpowered metric simply lacked precision.
4. **Multiple testing & sequential peeking (`Huyen p. 317` A/B/C/D & canary monitoring vs. `note-sad-l10-testing-discipline-pp056-065`, `note-sad-l10-islp-fwer-fdr-pp571-581`):** Running multi-variant A/B/C/D tests, slicing metrics post-hoc, or repeatedly peeking at canary dashboards without fixed-horizon/sequential alpha-spending rules inflates family-wise Type I error ($\text{FWER} = 1 - (1-\alpha)^m$). Control with pre-specified primary hypotheses, **no optional stopping**, and FWER (Bonferroni $\alpha/m$, NOT dividing raw $p$ by $m$ to look smaller!) or FDR (Benjamini–Hochberg) corrections.

---

## 7. Distribution Shifts, Drift Detection, and Observability

Real production inputs violate the i.i.d. stationarity assumption via **train-serving skew** (pipeline mismatches, biased collection) or **temporal non-stationarity** (`Huyen p. 266`).

### Formal Taxonomy from Joint Probability Factorizations (`Huyen pp. 273, 275`)

Starting from $P(X,Y) = P(Y \mid X)P(X) = P(X \mid Y)P(Y)$:

1. **Covariate Shift:** $P(X)$ changes while $P(Y \mid X)$ remains invariant (e.g., serving a clinical model calibrated on young patients to older patients with unchanged disease conditional given age/markers).
2. **Label Shift (Prior Shift):** $P(Y)$ changes while $P(X \mid Y)$ remains invariant (e.g., surge in seasonal disease prevalence $P(Y)$ where symptom manifestation given disease $P(X \mid Y)$ stays fixed).
3. **Concept Drift (Posterior Shift):** $P(Y \mid X)$ changes while $P(X)$ remains invariant ("same input, different output"—e.g., pre- vs post-COVID San Francisco apartment pricing or weekday vs weekend rideshare pricing, `p. 275`).
4. **Operational shifts outside the clean statistical trio (`p. 275`):**
   - *Feature change:* schema or unit breakages (`age` switched from years to months, silent `NaN` injection).
   - *Label schema change:* both $P(Y)$ and $P(X \mid Y)$ break (credit score scale `300–850` $\to$ `250–900`; splitting `NEGATIVE` into `SAD` and `ANGRY`, or adding a new pathology class $\implies$ head change + relabeling + full retrain).

### Practical Detection Pitfalls and Architectural Adaptation (`Huyen pp. 277, 280`)

- **Dimensionality reduction first (`p. 277`, `Fig 8-2`):** Raw high-dimensional two-sample tests (`MMDs`, KS) lose statistical power; project representations into lower dimensions first (Alibi Detect).
- **Spatial vs. temporal & reference-window confounding (`p. 277`, `Fig 8-3`):** Always match reference windows to known seasonality; choosing days 9–14 as the baseline falsely triggers a drift alert on day 15 of a stable weekly cycle, whereas days 1–14 correctly classify day 15 as stationary.
- **Rule out human/pipeline bugs before ML fixes (`pp. 266, 280`):** Feature NaNs, serialization skew, and unit regressions routinely masquerade as covariate drift.
- **Architectural levers (`p. 280`):** Trade off peak short-term feature accuracy for temporal stability; split separate models across heterogeneous drift speeds (fast SF housing market vs slow rural Arizona).
- **Monitoring vs. Observability (`p. 280`):** *Monitoring* tracks operational SLOs (`99.99%` = ~4 min/mo, `99.999%` = 26 s/mo downtime) and ML health metrics to flag **when** failure occurs; *observability / instrumentation* (timers, NaN counters, feature-transform logging, extreme-length alerts) gives root-cause visibility into **why**.

---

## 8. Operational Checklist for MLE Agents and Medical ML Benchmarks

For `workspace-thesis-mle-medical` (`AIDE` / `MLE-bench` / `ReX-MLE`, grounded in `Huyen pp. 115–318` + `DDIA p. 498` + `Vol 2 p. 210`):

1. **Audit ID & site columns before splitting:** Use GroupKFold on patient ID, scan session, or hospital/center (`Huyen p. 174`); inspect acquisition metadata for scanner/protocol leakage (`data-generation leakage`).
2. **Quarantine final test split & wrap all preprocessing inside CV folds:** Fit scalers, imputers, target encoders, and any SMOTE/oversampling **strictly inside each training fold** (`pp. 146, 173–174`). Never evaluate on resampled distributions.
3. **Equalize agent/baseline compute and tuning budgets:** Ensure compared pipelines receive equivalent hyperparameter/iteration budgets (`p. 182`) and log exact dataset/code digests (`p. 191`).
4. **Evaluate beyond aggregate AUROC/Accuracy:** Report Precision-Recall under clinical rarity (`p. 145`), reliability calibration (`calibration_curve` / Platt scaling, `p. 207`), subgroup slices against Simpson's paradox (`pp. 208–211`), and explicit FN vs FP clinical cost weighting (`p. 147`).
5. **Enforce frequentist statistical discipline in automated model selection/A-B checks:** Control FWER/FDR (`note-sad-l10-islp-fwer-fdr-pp571-581`) across repeated candidate evaluations on validation sets so search-loop overfitting does not silently leak validation noise into final claims.


---

## 9. Statistical Reliability, Dependent Samples, and Skewness Controls (Consolidation II Bridge)

Deep mathematical derivations, bounds, and textbook caveats for sections §§1–6 live in `note-statistical-inference-experimental-reliability`, `note-probabilistic-learning-map-kl-predictive-uncertainty`, and `note-convexity-conditioning-gradient-descent`:

- **Paired vs. independent agent comparisons (`Blitzstein p. 346`; `Dekking pp. 360, 416–428`):** Evaluating competing MLE pipelines across identical benchmark tasks induces positive within-pair covariance $\operatorname{Cov}(X, Y) > 0$, tightening $\operatorname{Var}(X - Y) = \operatorname{Var}(X) + \operatorname{Var}(Y) - 2\operatorname{Cov}(X, Y)$ (`note-statistical-inference-experimental-reliability` §2, §4). When variances across independent groups differ (`§28.3`), pooled $S_p^2$ is biased unless $n = m$; Dekking notes nonpooled $T_d$ does not follow a $t$-distribution even for normal data and substitutes nonpooled empirical bootstrap $t_d^*$ (explicitly omitting Welch–Satterthwaite).
- **Large-$n$ skewness trap (`Dekking Table 23.3`, PDF p. 357):** Nominal 95% large-sample CLT intervals drop to **`0.774` coverage ($n=20$)** and **`0.849` coverage ($n=100$)** under skewed `Par(2.1)` errors—directly threatening benchmark comparisons on heavy-tailed latency, loss, or clinical error metrics. Note that empirical bootstrap itself is not an unconditional guarantee under severe skewness, outliers, or tiny sample counts.
- **Correlated/duplicated rows vs. IID standard errors (`Blitzstein pp. 484–486`):** Identical copied runs ($X_i = Z$) yield $S_n = 0$ even as $\operatorname{Var}(\bar{X}_n) = \operatorname{Var}(Z) \not\to 0$, echoing cross-split duplicate leakage (§2) and correlated patient scans.
- **Multi-evidence calibration & likelihood independence (`Blitzstein pp. 70–75, 84–85`):** Updating sequential diagnostic or judge signals requires the conditional ratio $\frac{P(E_2 \mid D, E_1)}{P(E_2 \mid D^c, E_1)}$ rather than multiplying marginal likelihood ratios blindly on correlated predictions.

## 10. Clinical validation and agent selection · Consolidation III

For an agent study, enumerate what is visible when candidates are drafted, tuned, selected and finally graded. Test for group overlap at the right level (patient, scan, slide or site), keep preprocessing and threshold fitting within development, and log the native metric definition and effective run budget alongside every result. Preserve unresampled evaluation cohorts. A thresholded medal count can obscure improvements or regressions on tasks where nearly every run lies on the same side of the threshold.

TRIPOD+AI 12d/12e/27a address heterogeneity, reporting performance measures with rationale and handling poor-quality input. PROBAST+AI Development 4.4–4.5 and Evaluation 4.4–4.7 cover recalibration, overfitting, resampling, leakage, discrimination, calibration and utility. These are reporting and appraisal frameworks. The campaign has only the CLAIM 2024 abstract, so detailed CLAIM requirements still need primary-text verification.

AIRA’s Val/Test oracle diagnoses loss from final candidate selection after validation-guided search. Reserve this type of analysis for separate development traces. Pair actual baseline and intervention runs on task, split and seed and bootstrap paired differences across seeds within task. AIRA prefers 10–20 seeds under its own Lite variance. Use [the statistical synthesis](../mathematics/note-statistical-inference-experimental-reliability.md) to choose precision for the stated contrast, and [the probabilistic synthesis](note-probabilistic-learning-map-kl-predictive-uncertainty.md) for calibrated probabilities and scoring rules.

See [the AIDE adapter comparison](note-autonomous-mle-agent-architectures.md), [task-level audit](note-medical-mle-benchmarks-tasks-and-failure-modes.md) and [clinical experiment protocol](note-medical-ai-validation-and-agent-experiment-design.md) for provenance, worked examples and failure categories.

## Sources

- **Pages:** Designing Machine Learning Systems, designing-ml-systems.pdf, [pdf pp. 85–207](obsidian://learningos-material?sha256=e3b542b0350a4c24f155fee8eb09df08e742a7fe7508873af48da11b3424fc70&page=85)
- **Also used:** DDIA, pdf pp. 498–499; MLSysBook Vol 2, pdf pp. 210, 765; SaD slides; ISLP; statistical notes; TRIPOD+AI; PROBAST+AI; CLAIM; AIRA
- **Checked:** the pages exist
- **History:** Canonical synthesis candidate prepared by the agent from Huyen, DDIA, MLSysBook and the cited statistical notes; not yet Aram's synthesis.

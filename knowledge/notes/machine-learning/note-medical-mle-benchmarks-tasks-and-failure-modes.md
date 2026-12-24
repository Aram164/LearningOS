---
id: note-medical-mle-benchmarks-tasks-and-failure-modes
type: note
role: synthesis
title: Medical MLE Benchmarks, Clinical Task Mechanics, and Human-Winner Engineering
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-classification-metrics
- concept-cross-validation
- concept-ensemble-methods
- concept-sampling-bias
- concept-ml-lifecycle
- concept-data-leakage
- concept-class-imbalance
- concept-model-calibration
- concept-distribution-shift
- concept-autonomous-mle-agent
sources:
- source-rex-mle-paper
- source-bioml-bench-paper
- source-mle-bench-repository
- source-siim-isic-winning-solution
- source-aptos-winning-solution
- source-medmnist
- source-ptb-xl
- source-mimic-iv
contexts:
- workspace-thesis-mle-medical
---

# Medical MLE Benchmarks, Clinical Task Mechanics, and Human-Winner Engineering

- **Shows:** How medical MLE benchmarks measure agents, how their clinical tasks are constructed, and what winning human solutions reveal about reduced-scope setups.
- **Needs:** the MLE-agent benchmark basics and medical-imaging task evaluation.
- **Leaves out:** a new benchmark or evaluation run; these remain comparisons of published tasks and solutions.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

## Choose a benchmark by what it measures

MLE-bench repackages Kaggle tasks with agent-visible training data and a withheld grader. It screens 75 scored competitions and adds seven development tasks (paper PDF p. 3). Lite contains the 22 low-complexity tasks. Reconstruction from the original public training data can change the evaluation population relative to Kaggle. The pinned medal grading uses team counts 1–99, 100–249, 250–999 and ≥1000 and rounds scores to five decimals (`mlebench/grade_helpers.py:54,86–117`). A medal is a thresholded historical comparison. No medal tells you the threshold was not crossed. Task-native scores tell you how close the method came.

ReX-MLE compares 11 medical Kaggle tasks and 20 Grand Challenge tasks. Its paper reports GPT-5, H100 80 GB and 24 hours (PDF pp. 5–7). The pinned AIDE adapter defaults to 12 hours. Ten challenge preparations publish evaluator code and the adapter includes that script in the prompt when present. Labels remain in private data. This is evaluator-implementation exposure and its effect on scores has not been measured. A locally callable metric can help catch format or metric misunderstandings. Keep evaluator visibility constant in any controlled comparison.

BioML-bench extends the task range into biological and biomedical engineering. Its pinned AIDE adapter copies the solution script only. The prediction handoff and unpinned fork defaults were unverified. The paper remains URL-only. BioML-bench and ReX-MLE are distinct evaluation regimes.

## Candidate-task integrity audit

| Task and native outcome | Verified in MLE-bench `507f92e` | Consequence for experiment design |
|---|---|---|
| RANZCR CLiP, mean label-wise AUROC on chest radiographs | `classes.py` lists 9 targets and `grade.py` uses that list; `description.md` promises 11. Missing targets are CVC – Normal and Swan Ganz Catheter Present. `prepare.py:14` splits by row although metadata has PatientID. | The label omission is a demonstrated contract defect. Row splitting is a demonstrated design fact and a potential overlap risk. Patient overlap was not measured. Keep stock 9-label results distinct from any separately audited, patient-grouped 11-label evaluation. |
| SIIM-ISIC melanoma classification, binary AUROC | `prepare.py:16–38` holds out two TFRecord shards (`train00-2071`, `train06-2071`), totaling 4,142 records. The code calls the choice arbitrary. Its patient disjointness is unknown. Dataset prevalence is about 1.76% in the original 33,126 images. | Audit patient groups before drawing generalization conclusions. Preserve continuous AUROC and show calibration and threshold outcomes if probabilities are used. |
| APTOS 2019, ordinal diabetic retinopathy and quadratic weighted kappa | `prepare.py:16` performs a 90/10 row split without grouping or stratification. The available identifiers do not establish patient disjointness. `grade.py:31–35` computes QWK on integer grades. | Report prediction thresholds and estimate them inside development resampling. The staged winner page was gated, so the campaign did not verify any claimed winning threshold implementation. |
| Histopathologic Cancer Detection, patch AUROC | The pinned split operates on rows and data lacks slide or patient IDs. Nearby patch overlap is possible; it was not measured. `awards_medals: false` appears in the config, and no pinned non-YAML code reads it. | High reported AUROC compresses headroom. ReX-MLE reports 0.981–0.993 for agents and 0.983 under the original Kaggle human split; these are different test sets. The config flag gives no protection against medal computation. |
| HuBMAP kidney segmentation, Dice | `prepare.py:48` copies matching annotation JSON into public test data. The pinned benchmark README documents the scoring exposure. | Exclude exposed scores from evidence of generalization or define and label a separately audited evaluation. |

In AIRA Table 3, AIRA-Greedy with o3 reports zero medals on RANZCR and SIIM-ISIC across 20 seeds. In ReX-MLE Table 2, GPT-5 AIDE reports 0.807/0.910 AUROC on RANZCR and 0.879/0.881 on SIIM-ISIC without/with a winning-solution report. Those numbers use different agents, test splits, budgets, and outcome definitions and cannot be pooled. Table 2 does not report dispersion; the table and prose also disagree on whether a winning report was available for HCD.

## Human solutions and reduced-scope environments

The bound SIIM-ISIC winner paper (arXiv:2010.05351) motivates checking patient-aware validation, image resolution, augmentation, metadata, model diversity and rank ensembling. Rank averaging can combine differently scaled classifier outputs for ranking, while changing the interpretation of numerical scores as probabilities. A solution report is evidence for an engineering hypothesis. ReX-MLE Table 2 shows its transfer can be large on one task, small on another, and harmful on some segmentation tasks. In APTOS the solution detail remains an access-limited lead.

MedMNIST v2 and MedMNIST+ offer standardized small-image experiments, useful for evaluating setup reliability with modest compute. PTB-XL is an ECG reference with documented patient-respecting `strat_fold`; state its version (paper cohort 21,837 records from 18,885 patients; v1.0.3 21,799 from 18,869) and report per-label outcomes when averages hide rare-label performance. The source does not establish a universal macro-AUROC requirement. PTB-XL, MIMIC-IV and the APTOS winning page remain access-limited in this campaign. MIMIC-IV is credentialed and represents a different EHR data regime.

Simple Agents (PDF pp. 4, 6–7) optimizes pre- and post-processing around fixed Polaris, Cellpose and MedSAM tools. It reports the best test result among top validation-ranked functions pooled across 20 seeds of 60 trials, with no uncertainty for that result. Adding expert functions increased Polaris F1 from 0.867 to 0.929 and reduced the MedSAM aggregate from 0.971 to 0.888. Removing the 98-function menu increased the reported point estimates on all three tasks, by only 0.001 for Polaris. These specific comparisons are evidence about adapting fixed tools. A complete pipeline-building agent faces additional data, training, debugging and selection problems.

## Sources

- **Pages:** MLE-bench paper, mle-bench-2410.07095.pdf, [pdf pp. 3–7](obsidian://learningos-material?sha256=1dab9a33edeab25ea359c4d6857d03512ccd47ed5782631031cfe8dcbebe7988&page=3)
- **Also used:** ReX-MLE; BioML-bench; MLE-bench repository; MedMNIST; PTB-XL; MIMIC-IV; winning-solution writeups
- **Checked:** the pages exist

---
id: note-medical-mle-thesis-preparation-exercise-bank
type: note
role: exercise-bank
title: Medical MLE Agents — Curated Thesis Preparation Exercise Bank
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-classification-metrics
- concept-cross-validation
- concept-bootstrap
- concept-multiple-testing
- concept-sampling-bias
- concept-ensemble-methods
- concept-data-leakage
- concept-model-calibration
- concept-class-imbalance
- concept-autonomous-mle-agent
- concept-validation-search-overfitting
sources:
- source-mle-bench-repository
- source-aira-paper
- source-rex-mle-paper
- source-mle-star-paper
- source-rd-agent-paper
- source-siim-isic-winning-solution
- source-simple-agents-biomed-paper
- source-ptb-xl
- source-tripod-ai
- source-probast-ai
contexts:
- workspace-thesis-mle-medical
---

# Medical MLE Agents — Curated Thesis Preparation Exercise Bank

- **Shows:** Six thesis-preparation exercises on medical MLE agent evidence, benchmarks, validation and experimental design, each with a worked solution.
- **Needs:** the medical MLE synthesis notes and basic experimental methodology.
- **Leaves out:** new experimental results or a ready thesis proposal; solutions are operator-drafted.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

Reader exercises T1–T6, operator-drafted. Each has a worked solution. No learner verification has been recorded.

**T1.** A draft thesis table compares published MLE-bench Lite medal rates for AIDE o1-preview (34.3%), AIRA-Greedy o3 (47.73%), and MLE-STAR Gemini 2.5 Pro (63.6%). The author attributes the difference to MLE-STAR's block-ablation policy. Identify four confounds and give the closest controlled contrast available in MLE-STAR Table 1.

> [!success]- Solution
> 1. Coding backbones differ. Feedback models can differ too: MLE-bench Table 7, footnote 15, documents using GPT-4o feedback with non-OpenAI code models. Record both.
> 2. Hardware and budget differ. MLE-STAR used eight V100s and averaged 14.1 hours. AIRA used one H200 and a 24-hour overall budget. MLE-bench's pinned 500-step cap differs from the paper's 2,000.
> 3. Scaffolds, environments and tools differ. AIRA reports a 45.91% AIDE-Greedy reimplementation in its dojo versus the cited 35.23%. Treat that difference as evidence of protocol sensitivity; it does not isolate a single change.
> 4. Repetition and information access differ. MLE-STAR reports three-seed Gemini means with SEM and includes retrieval. AIRA uses more seeds in its main experiments. Published summaries therefore have different precision and exposures.
>
> The paper's matched Gemini 2.0 Flash rows compare 43.9 ± 6.2% and 25.8 ± 5.4% any medal, or +18.1 percentage points. The other AIDE rows came from the MLE-bench repository. The matched contrast compares systems; an ablation would be needed to isolate the block policy.

**T2.** In pinned MLE-bench RANZCR, compare `classes.py`, `grade.py`, `description.md` and `prepare.py`. Identify one demonstrated grader defect and one split risk. Explain how each changes a proposed evaluation.

> [!success]- Solution
> The grader uses the nine labels in `classes.py`. The description specifies 11. CVC – Normal and Swan Ganz Catheter Present are omitted, so the native aggregate differs from the documented endpoint. The preparation splits rows without grouping by PatientID. That creates a risk of correlated exams spanning partitions; the overlap itself was not measured. This is relevant to PROBAST+AI Evaluation 4.5 on leakage. Keep stock nine-label results identifiable. Any audited eleven-label variant should pin a separate evaluator and show patient disjointness and per-label reporting.

**T3.** Suppose a study uses a hypothetical patient-grouped SIIM-ISIC split. Model A upsamples positives during training and reports raw scores. Model B averages percentile ranks from 18 models. Explain what happens to AUROC under a strictly monotone score transformation and what calibration and threshold utility checks remain necessary.

> [!success]- Solution
> AUROC with half credit for ties estimates the chance a randomly drawn positive ranks above a negative. A strictly increasing transformation preserves that order and the ties. An idealized prior-odds correction under pure prior shift is monotone, but oversampling and refitting can change ranking. Averaging per-model ranks can also change the final order, so its AUROC is empirical.
>
> Class reweighting and percentile aggregation can change score semantics. A percentile is not a disease probability. Check calibration intercept and slope, a reliability plot and Brier score on an unresampled validation or test cohort. Fit any recalibration on development data and evaluate it separately. Evaluate threshold utility using observed predictions and consequences; a negative net benefit cannot be inferred merely from miscalibration. See TRIPOD+AI 12e and PROBAST+AI Development 4.4 and Evaluation 4.4/4.7. The grouped split is stipulated here; the stock benchmark uses a shard hold-out with unverified patient grouping.

**T4.** In a hypothetical cohort of 10,000 lesions with 176 melanomas, sensitivity is 0.90 and specificity is 0.85 at risk threshold 0.05. Compute expected net benefit against Treat-All and Treat-None. Separately, explain how macro and micro AUROC emphasize different aspects of a multilabel ECG model.

> [!success]- Solution
> At threshold 0.05 each false positive carries weight 0.05/0.95 = 1/19. Expected true positives are 158.4 and expected false positives are 1,473.6. Net benefit is (158.4 − 1,473.6/19)/10,000 ≈ 0.008084. Treat-All gives (176 − 9,824/19)/10,000 ≈ −0.034105 and Treat-None gives zero. The model adds about 0.81 true-positive equivalents per 100 compared with Treat-None at the specified exchange rate. It still makes false positives. These are illustrative calculations from rounded operating characteristics.
>
> Macro AUROC averages label-wise ranking performance equally. Micro AUROC pools sample-label scores, weights observations differently, and can hide uncommon label failures or reflect different inter-label score scales. Report label-wise results alongside the chosen summary and justify the aggregation. The campaign did not establish a universal macro-AUROC mandate for PTB-XL.

**T5.** In an illustrative AIRA-style diagnostic, Val/Val = 39%, Val/Test = 54%, and Test/Test = 55%. The first term governs search and the second governs final selection. Diagnose the bottleneck and design a paired evaluation of an intervention for three fixed tasks.

> [!success]- Solution
> Holding search fixed, switching selection to the test oracle adds 15 percentage points; test-guided search adds one further point under the test oracle. The observed loss is concentrated in final selection in this diagnostic. The oracle is a diagnostic device and should never pick the reported final model. Compare a frozen development-only selector against baseline on identical tasks, splits, seeds, models and resource limits, with the final test withheld. Report task-native scores and valid-submission rates, paired differences and stratified bootstrap intervals. AIRA Appendix I's ten-seed minimum and twenty-seed preference describe its ranking stability under its own setup. Use paired variance and the minimum meaningful effect to justify repetitions in the new three-task design.

**T6.** A teammate suggests injecting five winning notebooks and a 98-function API menu into each AIDE prompt, and launching 30 inner tuning trials for every Improve node. Use R&D-Agent Table 4, DS-Agent Fig. 6b and Simple Agents Table 4 / Fig. 7 to critique the two changes and propose a fair comparison.

> [!success]- Solution
> R&D-Agent's retrieval experiment declined from 35.1% to 32.0% overall and from 68.2% to 54.6% on Lite. DS-Agent observed degradation when retrieving more cases in its ablation. The fixed-tool Simple Agents protocol saw higher point estimates with the menu removed, but this was an optimistic best-of selection and the Polaris difference was only 0.001. Those results justify varying the scope of guidance; they do not establish that guidance always hurts. Control access to historical solutions so retrieval does not silently change the task.
>
> For Polaris, halving AutoML iterations shifted validation from 0.733 to 0.718 and test from 0.877 to 0.910. That motivates tracking whether heavier per-node tuning overuses a validation split and reduces exploration within a fixed budget. Compare one change at a time. Use matched compute, identical task contracts and splits, a fixed selection rule and paired seeds. Track invalid runs, time and test performance; keep any inner tuning inside development.

## Sources

- **Pages:** MLE-bench paper, mle-bench-2410.07095.pdf, [pdf pp. 3–7](obsidian://learningos-material?sha256=1dab9a33edeab25ea359c4d6857d03512ccd47ed5782631031cfe8dcbebe7988&page=3)
- **Also used:** AIRA; ReX-MLE; MLE-STAR; R&D-Agent; TRIPOD+AI; PROBAST+AI; winning-solution papers
- **Checked:** the pages exist
- **History:** Build note: reader exercises T1–T6 prepared by the operator; no learner verification recorded.

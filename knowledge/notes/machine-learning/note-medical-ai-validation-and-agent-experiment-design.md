---
id: note-medical-ai-validation-and-agent-experiment-design
type: note
role: synthesis
title: Clinical Validation Standards, Experimental Methodology, and Medical MLE Failure Taxonomy
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-cross-validation
- concept-classification-metrics
- concept-bootstrap
- concept-hypothesis-testing
- concept-multiple-testing
- concept-sampling-bias
- concept-simpsons-paradox
- concept-ml-fairness-explainability
- concept-data-leakage
- concept-distribution-shift
- concept-model-calibration
- concept-class-imbalance
- concept-statistical-power
- concept-autonomous-mle-agent
- concept-validation-search-overfitting
- concept-scoped-agent-memory
sources:
- source-tripod-ai
- source-probast-ai
- source-claim-2024
- source-google-ml-crash-course
- source-aira-paper
- source-mle-bench-paper
- source-mle-star-paper
- source-rd-agent-paper
- source-rex-mle-paper
- source-mlgym-paper
- source-simple-agents-biomed-paper
contexts:
- workspace-thesis-mle-medical
---

# Clinical Validation Standards, Experimental Methodology, and Medical MLE Failure Taxonomy

- **Shows:** Clinical validation standards, controllable experiment design and a failure taxonomy for medical MLE agents.
- **Needs:** basic clinical prediction study design and ML evaluation metrics.
- **Leaves out:** clinical guideline text reproduction and a full benchmark implementation; the note is a working taxonomy.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

## Three evidence levels

1. **Agent process.** Capture valid submission rate, crashes, timeouts, trial and token counts, time to first valid or best candidate, compute use, validation trajectories and failure causes. Index traces by task, version, run seed and configuration.
2. **Benchmark performance.** Preserve each task's native metrics and evaluation files, report paired differences on common splits, and record failure handling. Keep medal results as secondary thresholded outcomes. Avoid pooling heterogeneous metrics without a specified and justified aggregation.
3. **Clinical evaluation.** Decide whether the application needs ranking, calibrated patient risk, a fixed operating point or a decision rule. Report appropriate discrimination, calibration and utility evidence on a defensible held-out population, with uncertainty, clustered resampling and external validation where the intended claim requires it. A competition score alone cannot establish clinical performance.

TRIPOD+AI is reporting guidance. In the staged XML, 12d addresses heterogeneity across relevant clusters, 12e asks for performance measures and plots with rationale, and 27a covers handling poor-quality input. Its glossary includes decision curve analysis under model evaluation. PROBAST+AI is a risk-of-bias appraisal framework. Development 4.4 concerns recalibration after imbalance handling, and 4.5 concerns overfitting. Evaluation 4.4–4.7 cover evaluating without imbalance correction, avoiding leakage, repeating development steps inside resampling, and assessing relevant discrimination, calibration and net benefit. These references offer design checks. Their staged XML is not a PDF span. CLAIM 2024 is retained as a bibliographic lead from the available abstract; substantive checklist claims are unverified.

## Design a controllable change

- Fix task definitions, data and split digests, agent and adapter revisions, coding and feedback models, environment, tool access, wall-clock and API/GPU limits. Predefine the primary endpoint, invalid-run treatment and the one component varied. Log effective limits and stop reasons.
- Check patients, studies, slides or sites at the split boundary as required by the intended inference. Keep augmentation, resampling, normalization, thresholds, feature selection and model selection within the relevant training or validation folds. Audit copied files and evaluator visibility. Lock the final test from the agent and from iteration on the intervention.
- Pair baseline and variant by task, split and seed. Report run-level paired differences, stratified bootstrap intervals within the fixed task set and per-task results. Generalizing to new tasks requires an explicit task-sampling argument. A few tasks cannot support a broad medical population claim. Use a variance pilot and effect size to decide repeat counts.
- AIRA Appendix I (PDF p. 28) favors 10–20 seeds under its own MLE-bench Lite variance. It does not certify a sample size for a different endpoint, intervention, or three-task study. AIRA §5.3 and MLGym Tables 5–6 show why a candidate-selection loss should be tracked independently of finding a good candidate. Run any oracle diagnosis on disjoint analysis data and keep final evaluation sealed.

## Failure taxonomy

| Failure | Evidence or warning sign | Check or mitigation |
|---|---|---|
| Data contract | Modality parsing, image/metadata alignment, missing IDs and schemas | Minimal representative fixtures and explicit accepted inputs |
| Split and preprocessing leakage | RANZCR row split design; HuBMAP public test annotations demonstrated | Group checks and read-boundary audit, fold-local fitting, withhold labels |
| Task or metric mismatch | RANZCR 9 vs 11 labels, APTOS ordinal QWK | Pin evaluator, validate label coverage, fit thresholds during development |
| Execution reliability | Crashes, timeouts and invalid submissions waste candidate budget | Structured failure logs, sample-based debugging, submission format checks |
| Calibration and threshold drift | Upweighting and rank ensembles can change the meaning of a predicted score | Reliability diagrams, calibration intercept/slope, Brier score and calibration evaluated at target prevalence |
| Search and final selection | AIRA Val/Val and Val/Test gap; MLGym best-attempt vs submission gap | Compare selection on development data, freeze protocol and independently retest |
| Distribution shift and utility | Site, scanner, acquisition and severity differences can change performance | Versioned site/cluster slices, confidence intervals, missingness audit and external validation |
| Resource and provenance mismatch | Paper vs code step and time caps; changes in model, feedback, or evaluator visibility | Capture effective settings, rerun matched baselines and report failures, cost and uncertainty |

For the statistics behind paired contrasts and bootstrap intervals, see [Statistical Inference and Experimental Reliability](../mathematics/note-statistical-inference-experimental-reliability.md). For predictive probabilities and proper scoring rules, see [Probabilistic Learning](note-probabilistic-learning-map-kl-predictive-uncertainty.md). [The experiment playbook](note-ml-engineering-experiment-evaluation-playbook.md) supplies the broader workflow.

## Sources

- **Pages:** AIRA paper, aira-2507.02554.pdf, [pdf pp. 1–17](obsidian://learningos-material?sha256=0b3cba7c7f4b8ac09bbc5814f958df61cc3b62b5cac53efd3908f2dd03ed0cad&page=1)
- **Also used:** TRIPOD+AI; PROBAST+AI; CLAIM 2024; MLE-bench; MLE-STAR; R&D-Agent; ReX-MLE; MLGym
- **Checked:** the pages exist

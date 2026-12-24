---
id: note-autonomous-mle-agent-architectures
type: note
role: synthesis
title: Autonomous MLE Agent Architectures, AIDE Mechanics, and Scaffold Comparisons
created: '2026-12-06'
state: rough
authorship: operator-drafted
semantic_review: unreviewed
concepts:
- concept-ml-lifecycle
- concept-ml-systems
- concept-cross-validation
- concept-classification-metrics
- concept-ensemble-methods
- concept-bias-variance-tradeoff
- concept-data-leakage
- concept-autonomous-mle-agent
- concept-agent-computer-interface
- concept-validation-search-overfitting
- concept-scoped-agent-memory
sources:
- source-mle-bench-paper
- source-mle-bench-repository
- source-aide-paper
- source-aide-reference
- source-aira-paper
- source-mle-star-paper
- source-rd-agent-paper
- source-ml-master-paper
- source-piml-paper
- source-mle-dojo-paper
- source-ds-agent-paper
- source-autokaggle-paper
- source-mlgym-paper
- source-bioml-bench-paper
- source-simple-agents-biomed-paper
- source-anthropic-building-effective-agents
- source-anthropic-scaling-managed-agents
- source-hf-agents-course
contexts:
- workspace-thesis-mle-medical
---

# Autonomous MLE Agent Architectures, AIDE Mechanics, and Scaffold Comparisons

- **Shows:** How MLE agents, scaffolds and benchmarks work, with AIDE mechanics and a comparison of AIRA, MLE-STAR, R&D-Agent and related systems.
- **Needs:** basic machine-learning pipelines, validation metrics and the cited MLE-agent papers.
- **Leaves out:** a full reproduction of the scaffolds or benchmark implementations; results stay as reported.
- **Made by:** the agent, 6 Dec 2026, from the pages named at the end.

## Start here

A machine learning engineering agent writes and runs programs that solve an ML task. Give it data, an input and output contract, a scoring rule, and a budget. A single candidate can load training images, create a split, fit a classifier, compute validation AUROC, and write a prediction file. The **LLM** proposes and revises code. The **scaffold** decides what to try next, runs the code, captures results, manages memory, and selects the file to submit. The **benchmark** prepares the task and scores the chosen submission on held-out data.

Traditional AutoML typically chooses configurations inside a predefined search space, such as a model family and its hyperparameters. An MLE agent can change the program that defines the pipeline, including features, split logic, loss, training, and output formatting. This adds candidate expressivity and failure points. A candidate may crash, exceed its budget, produce an invalid file, or earn a strong validation score from a badly constructed split.

## From task description to submission

1. **Draft.** The scaffold asks the LLM for a plan and a Python script, then executes it. Initial drafts start separate branches.
2. **Observe.** Store the script, parent, run outcome, validation score when valid, and error output in the journal. Missing scores and malformed outputs require explicit handling.
3. **Debug or improve.** AIDE can repair a buggy leaf within its depth limit or refine the highest-scoring valid script. It summarizes prior attempts to keep the prompt bounded. The policy controls which branch receives time.
4. **Select and grade.** Choose a candidate using information available during development. The benchmark scores the final artifact on held-out data. Format-validation feedback, agent-created internal validation scores, and the final hidden score are distinct.

AIDE Algorithm 1 describes search over a tree of scripts, a search policy for choosing the parent, a summary operator for the history, a coding operator for proposing revisions, and a scalar evaluator (AIDE PDF p. 3). The upstream implementation summarizes good nodes and selects the highest-metric non-buggy candidate (`aide/agent.py:161–192`, `aide/journal.py:216`). An agent-computer interface is the set of actions and observations the scaffold exposes, including file navigation, edits, execution and outputs (MLGym PDF p. 9). Task-native file validation is therefore part of the experimental setup.

## Which AIDE ran?

| Component | Upstream AIDE `b39bb0e` | MLE-bench `507f92e` | BioML-bench `673f3d8` | ReX-MLE `b3d8f7c` |
|---|---|---|---|---|
| Package and models | Reference package. Code o4-mini, feedback GPT-4.1-mini, report GPT-4.1 | AIDE v6.3.3 fork. Default code and feedback GPT-4o (2024-08-06). Several code-model variants retain that feedback model | Unpinned AIxBio fork. Code and feedback GPT-4.1 (2025-04-14) | AIDE v6.3.3 fork. GPT-5 code and feedback by default. Some variants override both models and reporting |
| Limits | 20 steps, 1 h per execution, no total cap set in config | 500 steps in pinned code, 2,000 in paper Table 7. Total 24 h, per execution 9 h | 2,000 steps, 12 h total, 1 h per execution | 2,000 steps, 12 h default enforced by shell; paper reports 24 h. Per execution 9 h |
| Search and files | Five drafts, debug probability 0.5 and depth 3. Copies data | Debug probability 1 and depth 20. Symlinks data. Fork draft count unverified | Search defaults and copy behavior unknown in the unpinned fork | Debug probability 1 and depth 20. Symlinks data. Fork draft count unverified |
| Instructions and final artifact | Caller sets goal or task description. Journal picks best valid metric | Benchmark and task instructions plus format-check endpoint. Links best solution and submission into grading paths | Passes generic goal and eval strings plus task description. Adapter copies only `best_solution.py`. Prediction handoff unverified | Benchmark and task instructions plus available local grading script, including ten challenge preparation paths. AIDE adapter copies `best_solution.py` |

Pinned code references: upstream `aide/utils/config.yaml:17–71` and `aide/agent.py:161–192`; MLE-bench `agents/aide/config.yaml:2–24`, `requirements.txt`, `start.sh:81–85`, paper PDF pp. 16, 18 and footnote 15; BioML-bench `agents/aide/config.yaml:2–22`, `requirements.txt`, `start.sh:75–103`; ReX-MLE `rex-mle/agents/aide/config.yaml:2–26`, `start.sh:29,76–86,124–126`, paper PDF pp. 5–6. Upstream defaults postdate the benchmark runs. The pinned ReX-MLE 12 h timeout is executable behavior, while the nearby 24 h comment disagrees with that behavior. The published run’s effective override is unknown. Whether MLE-bench’s 500- or 2,000-step limit binds within 24 h is also unknown.

## What the compared architectures show

| Study and mechanism | Setting and outcome | What it supports |
|---|---|---|
| AIRA-dojo environment and OAIRA operators | MLE-bench Lite, 22 tasks, 1 H200, 24 CPU cores, 24 h, 4 h per execution. Main figures use R1 (20 seeds) and o3 (10) with stratified bootstrap CIs. AIRA’s own AIDE-Greedy o1-preview reimplementation reports 45.91% any-medal versus the cited 35.23%. With fixed R1/AIDE operators greedy scored 39.77%, MCTS 34.55–36.36%, evolution 39.61%. OAIRA greedy scored 45.45%, up 5.68 percentage points in the matched R1 setting. | Environment and operator differences can matter. The environment comparison includes reimplementation. OAIRA is a bundle, so the aggregate difference does not isolate memory. It gives draft and improve sibling plans and gives debug the ancestral repair chain. |
| MLE-STAR targeted block edits | MLE-bench Lite, 8 V100s and 96 vCPUs, 3 seeds, mean ± SEM, mean 14.1 h for MLE-STAR and 15.4 h for AIDE. MLE-STAR Gemini 2.5 Pro 63.6 ± 6.0%. The re-run Gemini 2.0 Flash contrast is 43.9 ± 6.2% vs AIDE 25.8 ± 5.4%, +18.1 percentage points. Other cited AIDE baselines were copied. | Localize a high-impact block with ablations, refine it and check data usage and leakage. Table 1 locates the matched comparison. Tables 5–6 illustrate the interaction of components, including a leakage-check example where internal scores rose while test performance fell. |
| R&D-Agent planning and sample debugging | 75 MLE-bench tasks, 1 V100, 12 vCPUs, 220 GB, 12 h, 3 runs, mean ± SEM. GPT-5 scored 35.1 ± 0.4% any-medal overall. Removing sample debugging gave 24.0% (−11.1 points). Retrieval from external competitions gave 32.0% overall vs 35.1%, and 54.6% vs 68.2% on Lite. | A short debug run can be valuable, and broader retrieval can have negative returns. Transfer to medical tasks is an open experiment. |
| ML-Master steerable reasoning | 75 tasks, A100 shared by three agents, 36 vCPUs, DeepSeek-R1, 12 h, 3 runs, 29.3 ± 0.8%. R&D-Agent’s re-run used V100 and GPT-5 and reports 16.9 ± 1.2%. | The re-run disables the steerable reasoning prefill on GPT-5, so this is not a controlled comparison of that feature (`ml-master/agent/mcts_agent.py:211–215,284–288,365–369`). |
| PiML persistent notebook execution / PiEvolve | PiML Table 1, 26 MLE-Pi tasks, A100 80 GB, o3-mini, 24 h, any medal 29.5% vs AIDE 23.1%. Repetition and uncertainty were not established in the campaign verification. | Persistent execution may amortize loading and preprocessing. PiEvolve explores branches in notebook state; measure memory, invalidation and restart costs before porting it. |
| Other scaffolds and outcomes | MLE-Dojo uses HumanRank = 1 − p/N over its own tasks. Its proposed detailed error percentages were unverified. MLGym Tables 5–6, 4 attempts, Claude 3.5 Sonnet on Blotto: best attempt 0.576, best submission 0.228. DS-Agent Fig. 6b examines retrieval count. AutoKaggle separates phases and uses schema checks and tests. | Measure final selection separately from discoverability, and verify any gain on the same task set, model, tools, resources, budget and repetition protocol. |

AIRA §5.3 compares validation-guided search and validation-selected output (Val/Val) with an experimental test-selected oracle (Val/Test), and also with test-guided search (Test/Test). The oracle helps locate losses due to selection in existing traces. Reusing the final test for live model selection would invalidate the evaluation. See [the clinical validation note](note-medical-ai-validation-and-agent-experiment-design.md) for a clean paired design.

AIRA §5.3 magnitudes, read in the paper on 2026-12-10 (PDF pp. 10–11): selecting on an independent
test set instead of validation (Val/Test) recovers 9–13 percentage points; running the search itself
on test (Test/Test) exceeds Val/Val by 9.4 pp (MCTS), 12.4 pp (evolution), 15.0 pp (AIRA-Greedy) and
16.6 pp (AIDE-Greedy); selecting the final node on test closes more than 60 % of the gap for greedy
search; submitting the top-3 nodes adds about 10 %. Two qualifications. First, every one of these is
a gap to a *noisy* oracle: `max_i T̂_i` overstates the pool's latent best by
`a_N σ_T √((1−√ρ_T)/(1+√ρ_T))`, so each figure is an upper bound on what a perfect selector could
recover, and part of it is unrecoverable by any selector. Second, MLGym's 0.576-vs-0.228 and
MLE-STAR's Tables 5–6 are **not** instances of this quantity: the first is a best-attempt versus
best-submission gap, and the second is a leakage-driven sign inversion in which validation and test
move in opposite directions (validation 0.8188 → 0.8677 while test 0.8033 → 0.7343). That case
belongs to `concept-data-leakage`, not to the winner's curse, and using it as an example of selection
optimism would teach the wrong mechanism. Finally, the counterexample: R&D-Agent's perfect-selection
oracle reaches 37.3 % any-medal against 34.7 % for the full system (about 93 %, PDF p. 9), a small
regret that shows selection is not always the bottleneck; its p. 8 ablations (debugging workflow
35.1 → 24.0, planning 26.7, exploration 25.3, reasoning 26.7, memory 32.0, retrieval 32.0) are
generation effects that happen to be measured against the same selection pipeline. Derivation of the
bias term: `note-candidate-selection-regret-and-winners-curse` §3.

## Sources

- **Pages:** AIDE paper, aide-2502.13138.pdf, [pdf pp. 1–11](obsidian://learningos-material?sha256=5fc52573eab9c8cb568b0c5aab6ee75752d198504babf8278ad23fe3d542cb41&page=1)
- **Also used:** MLE-bench; AIRA; MLE-STAR; R&D-Agent; PiML/PiEvolve; MLGym; other cited papers
- **Checked:** the pages exist

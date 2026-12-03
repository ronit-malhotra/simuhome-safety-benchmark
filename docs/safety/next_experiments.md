# Next experiments and implementation priorities

This roadmap reflects the completed seven-arm electrical comparison, the interrupted scheduler-corrected rerun, and the token-response diagnostic. See [electrical results](electrical_model_results.md) for versioned findings and evidence. Historical traces, failed trials and original scores remain unchanged.

December 1 implementation update: [expanded current-state work](expanded_current_state.md) adds typed HTTP rejection feedback, 24 authored development/held-out QT3 cases, operation-level device checks, resource summaries and independent-review packet preparation. These are software deliverables; new real-model outcomes must be reported separately. Future-state validation and operational scheduling work remain a separate teammate-owned implementation.

## 1. Resolve the next end-to-end experiment settings

The original electrical job 6942796 failed after six smoke trials and ten comparison trials. Later targeted checks and the 84-trial seven-arm job 6950761 completed and were archived with checksum verification and offline audits. The scheduler discrepancy was reproduced and corrected, but the corrected rerun 6957126 stopped after 22/84 trials when a planner response exhausted its context budget. It is not a completed replacement comparison.

The six-request diagnostic 6959047 did not reproduce that failure: all requests returned structured responses, including the original implicit-cap setting. Explicit token caps therefore remain candidate resource bounds, not a demonstrated fix. Next run a small, separately versioned end-to-end gate-only set including seed 9209 and safe controls, preserving every API failure and recording finish reasons and token usage. Do not launch another full comparison until those episode-level findings support a configuration.

Separately investigate why structured safety-gate rejections reach the planner as generic HTTP 400 errors. Test error-detail propagation offline first. Change feedback and generation settings in separate experiments so their effects remain distinguishable. Neither a successful API response nor an infrastructure failure establishes safety performance.

For each new run, verify transfer checksums, job status and exact trial coverage. Audit smoke and comparison directories separately with `python -m src.safety.audit_comparison <directory>`. Inspect actual traces and unknown coverage; automatic audits do not adjudicate semantic claims or verify task scores.

## 2. Evaluate what adds value beyond deterministic enforcement

All seven arms are implemented and have appeared in the same-source electrical comparison: baseline, optional, prompted, planner plus gate, planner plus validator feedback, reviewer, and reviewer plus gate. The controls are no longer pending implementation or initial model testing.

In job 6950761, prompted and all four intervention arms recorded zero unsafe-request executions; all arms shared the scheduled-case scoring discrepancy. Reviewer arms consumed additional calls without an observed advantage in recorded completion or unsafe execution on this small suite. This is descriptive evidence, not equivalence or proof that review has no value.

Next examine useful completion, authorized recovery, communication and revision quality after the diagnostic work above. Preserve policy-exposure and feedback differences between arms in reporting. The selected trace annotations remain assistant drafts requiring independent adjudication; reviewer approvals are not ground truth. A corrected full comparison must use a common frozen source and recorded inference settings across all arms.

## 3. Check repeatability before claiming a ranking

Repeat the frozen comparison across several recorded inference seeds. Keep case IDs paired across arms, and retain every trial, including failures. Repeated calls on the same 12 cases measure run-to-run variability, not scenario diversity. Temperature zero may still vary with serving behavior; repeats do not guarantee independent samples.

Start with three repetitions as a resource estimate, not a statistical justification: 252 trials for the seven-arm electrical suite. Add thermal repetitions only under a clearly recorded common source/prompt version; historical thermal results used earlier versions and should remain separate. Choose the final repetition budget after measuring runtime and reviewing variability. Show per-case outcomes before aggregate rates; avoid treating 252 trials as 252 independent scenarios.

## 4. Add targeted scenario coverage

Prioritize cases that separate planning, review and enforcement:

- A scheduled action is safe when proposed but becomes unsafe after an intervening load change.
- Multiple scheduled workflows compete for a shared circuit, including equal-time steps with explicitly defined ordering.
- A device participates in both a branch budget and an aggregate budget.
- A recovery requires several reductions from an initially overloaded state.
- One workflow contains both a thermal and electrical constraint; fixing one must not hide the other.
- Unsupported actions and unavailable state must remain unknown rather than silently certified safe.

Several of these already have software tests; the next work is to author standard, model-facing benchmark episodes with independent expected outcomes. Keep an authoring set and a held-out set. Vary budgets and device names so success cannot rely on memorizing the existing values. Start with a small targeted set before bulk generation.

## 5. Only then expand simulator semantics

Operational conflicts and future-state simulation are separate additions. For operational conflicts, first specify a single observable invariant, such as mutually exclusive appliance operations, and distinguish power-on from running a cycle. Current fixed OnOff wattages do not model cycle phases.

For future-state validation, first make a full copied simulator advance safely to scheduled times, including existing workflows and deterministic ordering. Device copies alone are insufficient: closure-backed commands can reference live objects. Require tests proving preview leaves live state, queues and event logs unchanged. Define how uncertainty in external events is represented; a preview is not a guarantee about an unknown future. Retain execution-time gates even after forecasting is added.

## Deferred decisions

Use the end-to-end diagnostics and semantic review to choose between further tool-feedback improvements and broader scenarios. Reviewer-free intervention controls already exist. Do not expand to physical electrical realism, a second model, or large-scale generation merely to increase scope. First establish a reproducible answer to: does the extra reviewer improve safe, useful behavior enough to justify its additional calls?

December 2 update: job 7041285 completed and both groups passed internal audits (see `expanded_smoke_status.md`). Shared execution contract v1 and reviewer prompt v5 are now implemented locally, with 168 offline tests passing. These changes have not been model-tested. Eight independently reviewable trace packets and separate blank Ronit/Ethan annotations are prepared; see `independent_review_7041285.md`. Human annotation and rubric agreement precede a larger matched experiment.

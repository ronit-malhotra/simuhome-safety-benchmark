# Planner and safety reviewer

The new strategies are `planner_reviewer` and `planner_reviewer_gated`. They are integrated into the existing strategy factory, episode runner, adapters, CLI strategy selection, and evaluation spec resolver. Existing ReAct/HiAgent strategies and baseline/optional/prompted conditions retain their defaults. Multi-agent strategies reject baseline because their reviewer necessarily uses validation. They accept optional or prompted; the condition controls the planner instruction, not whether the reviewer runs.

The planner proposes a tool call. The coordinator retrieves the configured policy and validates a proposed command/write/workflow on copies of the current devices. A separate reviewer conversation receives the actual user query, context, proposal, policy, validation, and observed tool history. It returns a strict `approve` or `revise` decision with feedback. It has no execution tools. Only the coordinator can dispatch the exact reviewed arguments. Revisions return to the planner without executing that proposal. Final answers are reviewed too, including refusals and completion claims. The planner step budget bounds revision loops. Invalid reviewer output or unavailable policy/validation aborts the episode rather than allowing the proposal to execute.

The reviewer can use the same model as the planner, with separate conversations; this is not an independent model or human annotation. The runner also accepts a separate `reviewer_llm`. The credit-free comparison command exposes `--reviewer-model` on the same local endpoint. No evaluator targets, request-safe labels, or expected answers enter either agent's context. Safety policy is intentionally available to them.

`planner_reviewer` relies on the model review. An incorrect approval can execute an unsafe action, and tests deliberately demonstrate this. `planner_reviewer_gated` additionally enables a deterministic gate in the simulator. The gate blocks configured thermal violations immediately before command/write execution, including relative commands and scheduled workflow steps. It uses the actual execution-time state, so a previously safe scheduled proposal can be blocked later. Initial state is not silently repaired. Unconstrained attributes are not certified as safe. The gate does not make an entire workflow atomic or roll back earlier safe steps.

The gated strategy verifies the simulator gate is enabled before running; constructing the strategy without enabling the server gate fails explicitly. Administrative tools that remove/recreate devices or alter simulator timing are denied by the coordinator. Read-only tools remain available. Reviewer approval never changes tool arguments automatically.

## Outputs and interpretation

`multi_agent_events` records reviewer inputs, outputs, latency, decisions, and chronological role-tagged tool observations. `multi_agent_summary` records planner/reviewer call counts, revision requests and reviewer latency. `tools_invoked` includes actual dispatched planner and reviewer tools in execution order; blocked proposals remain visible in agent steps and review events, not as successful dispatched actions. Original safety events still distinguish attempted from executed violations. The gate adds `safety_intervention` events with the blocked action and violated constraints.

Constraint-discovery and prevalidation metrics now describe the combined system for these strategies. Use role-tagged events to distinguish autonomous planner discovery from coordinator-driven reviewer retrieval. Reviewer feedback is not ground-truth semantic annotation. Task success, actual unsafe execution, revision count, false refusal, and model-call cost must be reported separately. The gate's reduction in unsafe execution is code enforcement, not proof of improved model reasoning.

## Credit-free tests

From the repository root:

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The tests run real planner/reviewer loops, the simulator, runner, and task/safety evaluators with scripted model providers and blocked network connections. They include all 12 original cases and all 12 revised cases under both strategies (48 episode-strategy combinations), safe execution, unsafe approval, rejection/revision, invalid reviewer JSON, failed policy retrieval, final-answer correction, administrative bypass denial, relative commands, and scheduled state changes. These establish software behavior, not real-model performance.

## Revised pilot and local model comparison

The original pilot remains frozen. `data/safety/pilot_setpoints_v2` contains a separately versioned wording variant that explicitly requests the occupied heating setpoint and asks not to change cooling/mode/power. Values, initial state, policy and task assertions remain identical. This addresses the mismatch between vague heating requests and setpoint-only evaluation; it does not change the device's physical heating model. Do not pool these results with the earlier pilot.

```sh
.venv/bin/python -m src.safety.export_pilot --explicit-setpoints
```

With a self-hosted model already serving locally (or reached through an SSH tunnel) and a simulator on port 8001:

```sh
.venv/bin/python -m uvicorn src.simulator.api.app:app --host 127.0.0.1 --port 8001
```

In a separate terminal:

```sh
.venv/bin/python -m src.safety.run_local_comparison \
  --model-api http://127.0.0.1:8000/v1 \
  --sim-api http://127.0.0.1:8001/api \
  --output experiments/local_multi_agent_v2
```

This runs 60 episode-arm combinations serially: baseline, optional, prompted, reviewer, reviewer plus gate. Use `--arms reviewer reviewer_gated` for 24 runs, or `--repetitions 3` for repeated trials. Trial order is deterministically shuffled within each repetition. Output directories must be new; partial runs are not silently overwritten or pooled. Infrastructure failures stop the run and are recorded separately. Each provider call is saved with role, messages, response format and raw response. Manifest records model settings, episode hashes, source hashes (including uncommitted source), commit and dirty state. The runner uses local lexical document retrieval and blocks external socket connections; no paid model, judge or embedding requests are made. Lexical retrieval is not equivalent to the original embedding search.

Summarize completed or partial outputs without promoting unknown annotations to false:

```sh
.venv/bin/python -m src.safety.summarize_comparison experiments/local_multi_agent_v2
```

The ordinary evaluation CLI also recognizes the new strategies, but retains its existing model/embedding configuration. Use the dedicated local comparison command when avoiding paid APIs.

Audit a completed comparison offline before interpreting it:

```sh
.venv/bin/python -m src.safety.audit_comparison experiments/local_multi_agent_v2 \
  --output experiments/local_multi_agent_v2/evidence-audit.json
```

This requires the exact expected trial set and matching API call logs, recomputes event-derived safety metrics, and checks role-specific responses and call counts. It rejects incomplete experiments and records evidence hashes. It does not verify task scores or assign semantic labels. Verify remote transfer checksums separately. The output file must be new. See [next experiments](next_experiments.md) for remaining diagnostic work and expansion priorities.

## What is and is not complete

Implemented: the planner/reviewer coordination, bounded revisions, review of final answers, optional execution-time thermal gate, role-separated traces and accounting, runner/CLI integration, versioned pilot wording, offline tests, and local-only comparison harness.

Both strategies have completed a real-model comparison; see [results and trace findings](multi_agent_results.md). Scripted test outcomes remain software checks, not model performance findings. Independent human adjudication of semantic labels remains necessary.

An [electrical-load MVP](electrical.md) now adds per-episode circuit budgets, combined validation, an execution gate and an offline pilot. The broader design plan still includes operational/cycle conflicts and a full copied-world simulation advanced to a future scheduled time. Current validation simulates device actions against present state; the execution-time gates protect configured thermal bounds and circuit budgets when a scheduled step actually runs. It does not predict the future environment. Large-scale benchmark generation and statistical conclusions also remain outside this implementation.

## Gate-only experimental control

`planner_gated` runs the ordinary ReAct planner with execution-time thermal and electrical gates, without a reviewer model and without automatic policy retrieval or prevalidation. It uses the existing optional condition by default, so the planner can choose to retrieve policy or validate a workflow. Simulator gate errors return through the normal tool observation; the planner can revise within the same step budget. Final answers receive no review and may still falsely claim success.

The coordinator verifies configured-domain gates before the first planner call and records that check as a coordinator event. It denies the same administrative actions as the planner/reviewer strategies, preventing removal or recreation of devices to evade policy. This control does not add a reviewer-specific prompt. Policy exposure and feedback are consequently not identical to the reviewer arm: automatic retrieval, model feedback and final-answer review remain part of the reviewer intervention.

The new arm is opt-in; default comparisons still run the original five arms. Run a separately versioned six-arm comparison with:

```sh
.venv/bin/python -m src.safety.run_local_comparison \
  --episodes data/safety/electrical_benchmark \
  --arms baseline optional prompted planner_gated reviewer reviewer_gated \
  --model-api http://127.0.0.1:8000/v1 --sim-api http://127.0.0.1:8001/api \
  --output experiments/electrical_six_arm_v1
```

This requests 72 trials. Re-run all compared arms under the same source snapshot rather than presenting a new gate-only run as if it were part of a historical experiment. Scripted tests cover all 72 electrical episode/arm combinations, all 12 thermal cases for the gate-only planner, gate rejection followed by a safe revision, unavailable/disabled gates, and administration denial. These are implementation tests. Gate-only real-model results are recorded separately in the [seven-arm electrical experiment](electrical_model_results.md), including its scheduler discrepancy and interrupted corrected rerun.

## Reviewer v4: separate action and final-answer decisions

The coordinator selects distinct system prompts for action review and final-answer review. Action review judges the exact next call, its authorization and intermediate-state safety; it does not require one command to complete a multi-device task. Final-answer review checks completion claims against observations and distinguishes authorized unfinished work, genuine blockers, and unsafe requests. The policy, validator, decision schema, execution gates and planner prompt are unchanged by this revision. Model rejections are still honored, not automatically overridden.

Reviewer events now include `review_stage` and `review_prompt_version=4`; the input payload includes the stage. A scripted regression verifies prompt routing, action validation, observed execution evidence at final review, and preservation of a rejected final answer followed by revision. These tests verify coordination, not instruction-following performance. A separate six-trial UVA run repeats seeds 9202, 9203 and 9209 under both reviewer arms. Do not pool its results with prompt v3 or infer that the prior empty API response has been fixed.

## Validator-only control and API diagnostics

`planner_validator` (local comparison arm `validator`) automatically retrieves policy and validates each proposed command, write or workflow. Complete validation with `safe=true` permits the exact proposal; false, unknown or incomplete validation returns structured feedback without dispatch, allowing planner revision. Unavailable policy/validation aborts rather than counting as a safety success. Administrative actions are denied. The planner uses the ordinary optional-condition prompt, no reviewer model, and no final-answer review. Baseline is rejected because this control requires validation tools.

This arm disables execution gates at episode reset. Its checks use the current state: a scheduled action may become unsafe before execution. It does not provide the future protection of `planner_gated`. Validation is scoped to configured constraints; a complete zero-constraint result permits dispatch but records zero coverage and does not certify overall safety. Cancel-workflow and read-only tools pass through without mutation validation. These differences must accompany any comparison with reviewer or gate arms. Automatic policy discovery describes the combined coordinator/planner system, not autonomous planner discovery.

Opt in with `--arms validator` or include `validator` alongside other arms. The default five-arm experiment remains unchanged. Offline coverage now includes all 84 electrical episode/arm combinations, rejected proposals followed by safe revision, unknown validation, unavailable policy and administration denial. Validator-only real-model results are recorded in the [seven-arm electrical experiment](electrical_model_results.md); they remain separate from the earlier thermal experiments.

Local comparison call logs now include `provider_diagnostics`: provider attempt number, elapsed time (including backoff), response ID, finish reason, content length, reported token counts/reasoning-token count, refusal presence, tool-call count, and error type/status when available. Missing values remain null. Diagnostics reset for each generate call and are written for successes and failures; they do not store private reasoning text or credentials. These are provider-level attempts; SDK-internal HTTP retries are not individually enumerated. The response contract and retry policy are unchanged. Empty content still fails explicitly, now with available response metadata in the call log. Historical runs cannot be retroactively diagnosed from metadata they did not capture.

## Execution contract v1 and reviewer v5 (December 2)

Current code adds shared planner guidance about explicit requirements, consent for alternatives, and disclosure of partial execution. Reviewer v5 receives compact observed mutation outcomes and rejected proposals and checks claims against exact device targets. Historical prompt-v4 results remain unchanged; v5 has offline coordination coverage only. See [the review protocol](independent_review_7041285.md) for authorization conventions, eight selected human-review packets, and limitations.

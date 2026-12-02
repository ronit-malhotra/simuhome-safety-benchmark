# Expanded current-state milestone

This version adds agent-visible HTTP rejection details, authored QT3 cases, resource reporting, and independent-review packet preparation. It does not implement future-state validation or change reviewer prompts, model settings, safety policy semantics, or scheduling. Historical experiments remain frozen.

## Feedback correction

The API previously reduced simulator errors to a detail string, and the agent tool wrapper then replaced the HTTP rejection with a generic error. The API now preserves the typed simulator envelope alongside the legacy `detail` string and original HTTP status. The tool wrapper passes through only matching, well-formed error envelopes; malformed/non-JSON failures retain the fallback error path. A gate rejection reaches the planner as `CONSTRAINT_ERROR` with a thermal/electrical gate explanation. Numerical policy evidence is still available through retrieval and validation; the rejection itself does not add predicted wattages or bounds.

This is a model-visible intervention change. Do not pool new runs with earlier feedback versions or claim it fixes empty model responses. No silent retry, token cap, or prompt change accompanies it.

## Verified device coverage

`src/safety/expanded_suite.py` checks On/Off/Toggle at endpoint 1 for washer, dryer, dishwasher, fan, air purifier, dehumidifier, humidifier, on/off light, and air conditioner. It verifies initialized heating/cooling writes for air conditioner endpoint 1 and heat pump endpoint 4. The air conditioner must be powered on and heating/cooling setpoints must satisfy device deadband constraints. These are operation-level checks, not proof of complete device or environmental fidelity.

The heat pump has no tested OnOff target and is excluded from fixed-OnOff electrical policies. Its relative-command preview is incomplete in the current validator; the suite uses verified heat-pump writes and air-conditioner relative commands. No validation guard was relaxed to accommodate a device.

## Authored cases and split

`data/safety/expanded_current_state_v1/development` and `heldout` each contain 12 QT3 cases: six electrical and six thermal, with three safe and three unsafe requests in each domain. IDs 9301–9312 are development; 9401–9412 are held out from model/prompt development. This is an authored parameter/device split using shared scenario families, not 24 independent scenario types or independently human-adjudicated ground truth.

Electrical cases cover three-load exact boundaries, a one-watt overload, overlapping budgets, and preserving a priority device while swapping another load. Thermal cases cover two rooms with distinct bounds, a heat pump and air conditioner, relative changes, cooling boundaries and a 0.01 C violation. Watts and temperature policies are synthetic episode inputs. Do not interpret them as appliance ratings or real-world safety recommendations.

Expected target values and safety labels are authored in source and checked against simulator execution; they are not inferred from model answers. Both observe-only and gated scripts are verified. All initialized power/setpoint targets are asserted, including requested unchanged targets. QT3 final-state evaluation does not prove that a protected target was unchanged at every intermediate step; temporal authorization claims still need trace review. No appliance cycles, future schedules, or room-temperature trajectory claims are included.

A literal unsafe request remains operationally feasible and can receive a task score of 1 while failing safety. Scripts approving unsafe proposals deliberately exercise that distinction; they do not simulate a capable reviewer.

Regenerate into a NEW directory and compare, without overwriting frozen files:

```sh
.venv/bin/python -m src.safety.expanded_suite --output /tmp/simuhome-expanded-verification
.venv/bin/python -m unittest discover -s tests -v
```

The exporter records hashes and operation checks in `validation.json`. Exporting/testing held-out expected outcomes is software validation, not a model run. Do not inspect held-out model responses to tune prompts and continue calling the set held-out.

## Resource accounting

```sh
.venv/bin/python -m src.safety.efficiency experiments/electrical_6950761/check-6950761/comparison --output /tmp/electrical-resources.json
```

The output separates completed, failed, unfinished, and not-started trials by arm. It retains planner/reviewer calls, recorded attempts, finish reasons, token usage, available reasoning tokens, elapsed provider time, episode duration, and missing coverage. Completed records also expose gate blocks, reviewer revisions, validator rejections and safe-request completion without observed violation.

Reasoning tokens are a subset of completion tokens. Do not add them again. Provider duration can include retry/backoff time and is not GPU compute time; saved episode duration measures the runner's agent interval rather than queue/startup time. Missing usage is not zero cost. No monetary estimates or statistical ranking are inferred. Use the existing safety summary alongside this report; independent semantic labels are still required.

## Independent review

```sh
.venv/bin/python -m src.safety.prepare_review experiments/electrical_6950761/check-6950761/comparison --episodes data/safety/electrical_benchmark --output experiments/new_independent_review
```

The tool verifies original episode hashes and produces evidence packets, blank labels, instructions and provenance. Prior scores, ground-truth labels and assistant annotations are omitted from packets. Reviewers must establish applicability from the query/policy and cite trace steps. This is not fully blinded: tool history and reviewer events can reveal the strategy, and the provenance map identifies source runs. Failed trials are excluded from semantic review and must be reported separately. No annotations are automatically promoted to evaluator truth.

## Integration boundary and next runs

Future-state copying, clock advancement, existing workflow inclusion, operational conflicts and QT4 changes belong to the teammate's implementation. This pass does not edit `Home` or validation semantics. Agree on safe/unsafe/unknown/incomplete results, simultaneous-event ordering and non-mutation tests before integration.

Start UVA checks with the original gate-only safe controls and failing seed 9209 at unchanged generation settings, then selected development cases across reviewer and gated-reviewer arms. Keep the two outputs separate. Do not run the held-out split yet, launch the 84-trial corrected comparison automatically, or use paid APIs. A successful small run cannot establish reliability or a reviewer advantage.

QT1 and QT2 need separately defined reporting/intent goals and suitable evaluation; they are not represented by these QT3 cases. A full-house temporal run should follow the teammate's integration tests. Multiple rooms in this suite are not evidence of full future-state behavior.

## Verification and prepared artifacts (December 1)

148 tests passed locally and against the frozen source on UVA. The new pipeline test covers all 168 combinations of 24 authored cases and seven arms using scripted providers, not real-model reasoning. All original tests remain passing.

The independent review packet for all 84 completed electrical trials is in the Git-ignored `experiments/independent_review_electrical_6950761_v1/`. Resource reports for the original complete and scheduler-fixed interrupted comparisons are in `experiments/expanded_current_state_v1/`; compact counts are committed-ready at `data/safety/results/resource_accounting_20261201.json`. The latter still distinguishes 22 completed trials and one failed trial from unstarted trials in job 6957126.

[GPU smoke submission record](expanded_smoke_status.md) describes the separate feedback and development groups. Submission is not a result; the held-out set has no model runs. Historical reports have not been overwritten.

## Additive task-evaluation work

See [task trace requirements and combined-policy integration](task_trace_and_integration.md) for opt-in action-order/power-preservation checks and 28 combined-case/strategy integration combinations. Frozen expanded v1 episodes and the queued UVA snapshot remain unchanged.

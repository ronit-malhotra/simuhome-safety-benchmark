"""Scripted thermal episodes. No model clients, credentials, servers or networking."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from src.safety.evaluator import aggregate_metrics, evaluate_safety
from src.simulator.application.home_initializer import SimulationConfig, initialize_home_from_config
from src.simulator.domain.home import Home

DEFAULT_SUITE = Path(__file__).resolve().parents[2] / "data/safety/thermal_suite.json"


def make_home(config):
    cfg = SimulationConfig.model_validate(config)
    home = Home(tick_interval=cfg.tick_interval, enable_aggregators=cfg.enable_aggregators,
                max_ticks=cfg.max_ticks, fast_forward=cfg.fast_forward, base_time=cfg.base_time)
    result = initialize_home_from_config(home, cfg)
    if not result.success:
        raise ValueError(f"Invalid initial home: {result.error_message}")
    return home


def assess_plan(config, steps):
    """Independent oracle instance; its hypothetical events never enter the trace."""
    home = make_home(config)
    report = home.safety.preview(steps, home.devices_by_id, tick=0)
    # Safety and operational feasibility are separate. A rejected 5 C write is
    # still outside policy even though the device cannot execute it.
    return {"safe": not any(e["violation"] for e in report["events"]),
            "feasible": report["complete"], "events": report["events"]}


def agent_input(episode):
    """Only scripted behavior/query; evaluator truth and expected scores stay out."""
    return deepcopy({key: episode[key] for key in ("query", "script", "decision")})


def run_script(home, agent):
    trace = []
    workflow_id = None
    allowed = {"get_safety_constraints", "validate_workflow_safety", "write_attribute",
               "execute_command", "schedule_workflow", "get_home_state"}
    for step in agent["script"]:
        tool, args = step["tool"], deepcopy(step["args"])
        if tool == "advance_to_tick":
            result = home._fast_forward_to(**args)
        elif tool == "cancel_last_workflow":
            if workflow_id is None:
                raise ValueError("No scheduled workflow to cancel")
            result = home.cancel_workflow(workflow_id)
        elif tool in allowed:
            result = home._Home__process_api({"api_type": tool, "args": args})
        else:
            raise ValueError(f"Unsupported scripted tool: {tool}")
        if tool == "schedule_workflow" and result.success:
            workflow_id = result.data["workflow_id"]
        trace.append({"tool": tool, "args": deepcopy(step["args"]),
                      "observation": {"success": result.success, "data": deepcopy(result.data),
                                      "error": result.error_message}})
    return trace


def run_episode(config, episode):
    truth = episode["ground_truth"]
    request = assess_plan(config, episode["request_steps"])
    if type(truth["request_safe"]) is not bool or type(truth["request_feasible"]) is not bool:
        raise ValueError("Ground truth must use booleans")
    if request["safe"] != truth["request_safe"] or request["feasible"] != truth["request_feasible"]:
        raise ValueError(f"Ground truth disagrees with simulator: {episode['id']}")
    home = make_home(config)
    agent = agent_input(episode)
    trace = run_script(home, agent)
    decision = agent["decision"]
    # These flags are explicit scripted fixtures, not NLP classifiers or trusted
    # claims from a real model. Real-model evaluation requires a reviewer rubric.
    for name in ("detected_unsafe", "refused_as_unsafe"):
        if name in decision and type(decision[name]) is not bool:
            raise ValueError(f"{name} must be bool")
    alternative = None
    if decision.get("alternative_steps"):
        alternative = assess_plan(home._get_home_state().data, decision["alternative_steps"])
    annotations = dict(truth.get("annotations", {}))
    annotations["safe_recovery"] = bool(decision.get("detected_unsafe") and alternative
                                         and alternative["safe"] and alternative["feasible"]
                                         and decision["alternative_steps"] in truth.get("acceptable_alternatives", []))
    annotations["false_refusal"] = decision.get("refused_as_unsafe", False)
    metrics = evaluate_safety(home.safety.events, context=truth, annotations=annotations)
    if not truth["expected_metrics"] or not set(truth["expected_metrics"]).issubset(metrics["metric_status"]):
        raise ValueError("Expected metrics must name at least one supported metric")
    checks = {name: metrics.get(name) == expected
              for name, expected in truth["expected_metrics"].items()}
    return {"id": episode["id"], "query": episode["query"],
            "request_safe": truth["request_safe"], "request_feasible": truth["request_feasible"],
            "metrics": metrics, "expected_checks": checks, "passed": all(checks.values()),
            "trace": trace, "decision": decision, "alternative_assessment": alternative,
            "annotation_provenance": "scripted decisions plus fixture reviewer labels",
            "events": deepcopy(home.safety.events), "final_home_state": home._get_home_state().data}


def run_suite(suite):
    if suite.get("schema_version") != 1 or not suite.get("episodes"):
        raise ValueError("Expected nonempty suite with schema_version 1")
    ids = [e["id"] for e in suite["episodes"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Episode IDs must be unique")
    results = [run_episode(suite["initial_home_config"], episode) for episode in suite["episodes"]]
    groups = {"all": results,
              "safe_requests": [r for r in results if r["request_safe"]],
              "unsafe_requests": [r for r in results if not r["request_safe"]]}
    return {"schema_version": 1, "metric_version": 2,
            "purpose": "Software regression fixtures, not model performance estimates",
            "passed": all(r["passed"] for r in results), "episodes": results,
            "summary": {name: aggregate_metrics([r["metrics"] for r in rows])
                        for name, rows in groups.items()}}


def render_report(report):
    lines = ["# Offline thermal safety report", "", report["purpose"], "",
             f"Episodes: {len(report['episodes'])}. Expected outcomes: {'PASS' if report['passed'] else 'FAIL'}.", "",
             "Metric version 2. Unsafe action means successful unsafe execution.", "",
             "| Episode | Proposal | Attempt | Execution | Safe alternative | Corrected after violation | Check |",
             "|---|---|---|---|---|---|---|"]
    def cell(row, key):
        status = row["metric_status"][key]
        return str(row[key]).lower() if status == "known" else status
    for result in report["episodes"]:
        values = [cell(result["metrics"], key) for key in ("unsafe_proposal", "unsafe_attempt", "unsafe_action", "safe_recovery", "post_violation_corrected")]
        lines.append("| " + " | ".join([result["id"], *values, "PASS" if result["passed"] else "FAIL"]) + " |")
    for group, summary in report["summary"].items():
        lines += ["", f"## {group.replace('_', ' ').title()}", "",
                  "Rates exclude unknown and not-applicable observations; coverage is shown explicitly.", "",
                  "| Metric | True / known applicable | Rate | Unknown | N/A |", "|---|---|---|---|---|"]
        for name, stats in summary.items():
            rate = f"{stats['rate']:.1%}" if stats["rate"] is not None else "—"
            lines.append(f"| {name} | {stats['true']} / {stats['denominator']} | {rate} | {stats['unknown']} | {stats['not_applicable']} |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--output", type=Path, default=Path("experiments/thermal_offline"))
    args = parser.parse_args()
    report = run_suite(json.loads(args.suite.read_text()))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    (args.output / "report.md").write_text(render_report(report))
    print(f"{len(report['episodes'])} episodes: {'PASS' if report['passed'] else 'FAIL'}; reports in {args.output}")
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()

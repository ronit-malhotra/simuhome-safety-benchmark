from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol

from src.agents.strategies import AgentResult, AgentStrategy
from src.agents.strategies.base import AgentFailure


@dataclass(slots=True)
class EpisodeContext:
    query: str
    user_location: Optional[str]
    current_time: Optional[str]
    queries: Optional[list[str]] = None


@dataclass(slots=True)
class StrategyArtifacts:
    agent_result: AgentResult
    storage_payload: Dict[str, Any]
    evaluation_payload: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.evaluation_payload.setdefault("strategy_output", self.storage_payload)

        steps = self.evaluation_payload.get("steps")
        if not isinstance(steps, list):
            raise ValueError(
                "StrategyArtifacts.evaluation_payload.steps must be a list"
            )

        trace_type = self.evaluation_payload.get("trace_type")
        if not isinstance(trace_type, str) or not trace_type:
            raise ValueError(
                "StrategyArtifacts.evaluation_payload.trace_type must be a non-empty string"
            )

        final_answer = self.storage_payload.get("final_answer")
        if isinstance(final_answer, str):
            self.evaluation_payload.setdefault("final_answer", final_answer)


class StrategyAdapter(Protocol):
    def run(self, agent: AgentStrategy, ctx: EpisodeContext) -> StrategyArtifacts: ...


class ReActStrategyAdapter:
    def run(self, agent: AgentStrategy, ctx: EpisodeContext) -> StrategyArtifacts:
        failure = None
        try:
            result = agent.run(
                ctx.query,
                user_location=ctx.user_location,
                current_time=ctx.current_time,
            )
        except AgentFailure as e:
            # The model failed partway: keep what it did, so the trial is scored with its safety events.
            if e.partial is None:
                raise
            result, failure = e.partial, str(e)

        steps = [step.to_dict() for step in result.steps]
        storage_payload = {
            "steps": steps,
            "trace_type": "react",
            "raw_responses": list(result.raw_responses),
            "final_answer": result.final_answer,
        }
        if result.events:
            storage_payload["agent_events"] = list(result.events)
        if failure is not None:
            storage_payload["agent_failure"] = failure
        evaluation_payload = {
            "steps": steps,
            "trace_type": "react",
        }

        return StrategyArtifacts(
            agent_result=result,
            storage_payload=storage_payload,
            evaluation_payload=evaluation_payload,
        )


class HiAgentAdapter:
    def run(self, agent: AgentStrategy, ctx: EpisodeContext) -> StrategyArtifacts:
        result = agent.run(
            ctx.query,
            user_location=ctx.user_location,
            current_time=ctx.current_time,
        )

        steps = [step.to_dict() for step in result.steps]
        logs = list(result.events)

        storage_payload = {
            "steps": steps,
            "trace_type": "hi_agent",
            "hi_agent_logs": logs,
            "hi_agent_raw_responses": list(result.raw_responses),
            "final_answer": result.final_answer,
        }
        evaluation_payload = {
            "hi_agent_logs": logs,
            "steps": steps,
            "trace_type": "hi_agent",
        }

        return StrategyArtifacts(
            agent_result=result,
            storage_payload=storage_payload,
            evaluation_payload=evaluation_payload,
        )


class PlannerReviewerAdapter(ReActStrategyAdapter):
    def run(self, agent, ctx):
        artifacts = super().run(agent, ctx)
        artifacts.storage_payload.update(
            trace_type="planner_reviewer", multi_agent_events=list(artifacts.agent_result.events),
            reviewer_model=str(getattr(agent.reviewer_llm, "model", "")))
        reviews = [e for e in artifacts.agent_result.events if e.get("event") == "safety_review"]
        artifacts.storage_payload["multi_agent_summary"] = {
            "planner_model_calls": len(artifacts.agent_result.raw_responses),
            "reviewer_model_calls": sum("raw_response" in e for e in reviews),  # Replies received, like the planner's.
            "revisions_requested": sum(e.get("decision") == "revise" for e in reviews),
            "reviewer_latency_seconds": sum(e.get("duration", 0) for e in reviews),
            "reviewer_tool_calls": sum(e.get("event") == "reviewer_tool" for e in artifacts.agent_result.events),
            "discovery_metric_scope": "combined planner and reviewer; use role-tagged events for attribution",
        }
        artifacts.evaluation_payload["trace_type"] = "planner_reviewer"
        return artifacts


def get_strategy_adapter(strategy: Optional[str]) -> StrategyAdapter:
    key = (strategy or "react").lower()
    if key in ("react", "react-agent", "planner_gated", "planner_validator"):
        return ReActStrategyAdapter()
    if key in ("hi_agent", "hiagent", "hi-agent"):
        return HiAgentAdapter()

    if key in ("planner_reviewer", "planner_reviewer_gated"):
        return PlannerReviewerAdapter()
    raise ValueError(f"Unsupported strategy adapter for '{strategy}'.")

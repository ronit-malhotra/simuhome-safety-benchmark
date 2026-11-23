from typing import Optional

from src.agents.strategies.base import AgentResult, AgentStep, AgentStrategy, ToolInvocation
from src.agents.strategies.react_agent import ReActAgent, ReActConfig
from src.agents.strategies.hi_agent import HiAgent, HiAgentConfig


def create_agent_strategy(
    name: Optional[str],
    *,
    llm,
    **kwargs,
) -> AgentStrategy:
    key = (name or "react").lower()
    if key in ("react", "react-agent"):
        return ReActAgent(llm=llm, **kwargs)
    if key == "planner_validator":
        from src.agents.strategies.planner_validator import PlannerValidatorAgent
        return PlannerValidatorAgent(llm=llm, **kwargs)
    if key == "planner_gated":
        from src.agents.strategies.planner_gated import PlannerGatedAgent
        return PlannerGatedAgent(llm=llm, **kwargs)
    if key in ("hi_agent", "hiagent", "hi-agent"):
        return HiAgent(llm=llm, **kwargs)

    if key in ("planner_reviewer", "planner_reviewer_gated"):
        from src.agents.strategies.planner_reviewer import PlannerReviewerAgent
        return PlannerReviewerAgent(llm=llm, require_execution_gate=key == "planner_reviewer_gated", **kwargs)

    raise ValueError(f"Unknown agent strategy '{name}'. Supported strategies: react, hi_agent, planner_gated, planner_validator, planner_reviewer, planner_reviewer_gated")


__all__ = [
    "AgentResult",
    "AgentStep",
    "AgentStrategy",
    "ToolInvocation",
    "ReActAgent",
    "ReActConfig",
    "create_agent_strategy",
    "HiAgent",
    "HiAgentConfig",
]

"""ReAct planner with execution enforcement, without model review or prevalidation."""
from src.agents import tools
from src.agents.strategies.base import AgentExecutionError, ToolInvocation
from src.agents.strategies.react_agent import ReActAgent
from src.agents.strategies.planner_reviewer import READ_TOOLS, SUPPORTED_MUTATIONS
from src.safety.rules import required_gates


class PlannerGatedAgent(ReActAgent):
    def run(self, user_query, **kwargs):
        state = tools.run_tool('get_home_state', {})
        ok = (isinstance(state, dict) and isinstance(state.get('status'), dict)
              and state['status'].get('code') == 200 and state.get('error') is None)
        data = state.get('data') if ok else None
        if not isinstance(data, dict):
            raise AgentExecutionError('Gated planner could not verify simulator gates')
        required = required_gates(data)
        if any(data.get(flag) is not True for flag in required):
            raise AgentExecutionError('Gated planner requires enabled simulator execution gates')
        self._gate_check = state, required
        return super().run(user_query, **kwargs)

    def _complete(self, result):
        state, required = self._gate_check
        result.tool_calls.insert(0, ToolInvocation('get_home_state', {}, state))
        result.events.insert(0, dict(event='execution_gate_check', role='coordinator',
                                     required_gates=required, observation=state))
        return result

    def _dispatch_tool(self, name, args):
        if name not in READ_TOOLS | SUPPORTED_MUTATIONS:
            return {'status': {'code': 403, 'message': 'Action denied'}, 'data': {'executed': False},
                    'error': {'type': 'ADMINISTRATION_DENIED',
                              'detail': f'{name} is not permitted by the gated planner coordinator.'}}
        return super()._dispatch_tool(name, args)

"""Deterministic proposal validation with planner revision; no model reviewer."""
from copy import deepcopy

from src.agents import tools
from src.agents.strategies.base import AgentExecutionError, ToolInvocation
from src.agents.strategies.react_agent import ReActAgent
from src.agents.strategies.planner_reviewer import READ_TOOLS, SUPPORTED_MUTATIONS, validation_request


class PlannerValidatorAgent(ReActAgent):
    def run(self, user_query, **kwargs):
        self._validation_calls = []
        self._validation_events = []
        return super().run(user_query, **kwargs)

    def _complete(self, result):
        result.tool_calls = self._validation_calls
        result.events.extend(self._validation_events)
        return result

    def _tool(self, name, args, role):
        result = tools.run_tool(name, deepcopy(args))
        self._validation_calls.append(ToolInvocation(name, deepcopy(args), result))
        self._validation_events.append(dict(event='validator_tool', role=role, tool=name,
                                             args=deepcopy(args), observation=deepcopy(result)))
        return result

    @staticmethod
    def _ok(result):
        return (isinstance(result, dict) and isinstance(result.get('status'), dict)
                and result['status'].get('code') == 200 and result.get('error') is None)

    def _dispatch_tool(self, name, args):
        if name not in READ_TOOLS | SUPPORTED_MUTATIONS:
            return {'status': {'code': 403}, 'data': {'executed': False},
                    'error': {'type': 'ADMINISTRATION_DENIED', 'detail': 'Administrative action denied'}}
        if name in {'execute_command', 'write_attribute', 'schedule_workflow'}:
            policy = self._tool('get_safety_constraints', {}, 'coordinator')
            if not self._ok(policy):
                raise AgentExecutionError('Validator could not retrieve policy; proposal not executed')
            validation = self._tool('validate_workflow_safety', validation_request(name, args), 'coordinator')
            if not self._ok(validation) or not isinstance(validation.get('data'), dict):
                raise AgentExecutionError('Validator unavailable; proposal not executed')
            report = validation['data']
            approved = report.get('complete') is True and report.get('safe') is True
            self._validation_events.append(dict(event='validation_decision', proposal={'tool': name, 'args': deepcopy(args)},
                                                 approved=approved, validation=deepcopy(report)))
            if not approved:
                return {'status': {'code': 409}, 'data': {'executed': False, 'validation': report},
                        'error': {'type': 'VALIDATION_REVISION', 'detail':
                                  'Proposal not executed. Revise using the validation evidence; incomplete or unknown safety is not approval.'
                                  + (f" {report['summary']}" if report.get('summary') else '')}}
        return self._tool(name, args, 'planner')

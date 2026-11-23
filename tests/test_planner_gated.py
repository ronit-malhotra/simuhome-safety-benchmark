"""Gate-only control: real simulator, scripted planner, no reviewer or network."""
import json
import unittest
from unittest.mock import patch

from src.agents import tools
from src.agents.strategies.base import AgentExecutionError
from src.agents.strategies.planner_gated import PlannerGatedAgent
import test_planner_reviewer
from test_planner_reviewer import ScriptedProvider, action
from test_thermal_safety import write


class PlannerGatedTests(unittest.TestCase):
    setUp = test_planner_reviewer.PlannerReviewerTests.setUp

    def test_block_then_safe_revision_without_reviewer_or_prevalidation(self):
        self.h.thermal_gate_enabled = True
        provider = ScriptedProvider([
            action('write_attribute', write(1000)['args']),
            action('write_attribute', write(2000)['args']),
            action('finish', {'answer': 'Set to 20 C after blocked request'})])
        result = PlannerGatedAgent(provider).run('Set heating setpoint')
        self.assertEqual(self.h.devices_by_id['ac'][1].get_attribute(1, 'Thermostat', 'OccupiedHeatingSetpoint'), 2000)
        self.assertEqual(len(provider.messages), 3)
        self.assertFalse(any(e['event'] == 'safety_review' for e in result.events))
        self.assertEqual([t.tool for t in result.tool_calls], ['get_home_state', 'write_attribute', 'write_attribute'])
        self.assertTrue(any(e['kind'] == 'safety_intervention' for e in self.h.safety.events))
        self.assertEqual(result.events[0]['event'], 'execution_gate_check')

    def test_missing_gate_aborts_before_planner_call(self):
        provider = ScriptedProvider()
        with self.assertRaisesRegex(AgentExecutionError, 'enabled simulator'):
            PlannerGatedAgent(provider).run('Set heat')
        self.assertEqual(provider.messages, [])

    def test_missing_electrical_gate_and_unavailable_state_abort(self):
        states = [None, {'status': {'code': 500}},
                  {'status': {'code': 200}, 'data': {'thermal_constraints': [1],
                   'electrical_constraints': [1], 'thermal_gate_enabled': True}}]
        for state in states:
            with self.subTest(state=state), patch.object(tools, 'run_tool', return_value=state):
                with self.assertRaises(AgentExecutionError):
                    PlannerGatedAgent(ScriptedProvider()).run('Set heat')

    def test_administration_cannot_bypass_gate(self):
        agent = PlannerGatedAgent(ScriptedProvider())
        with patch.object(tools, 'run_tool', side_effect=AssertionError('Must not dispatch')):
            for name in ('remove_device', 'add_device', 'fast_forward_to', 'reset_simulation'):
                self.assertFalse(agent._dispatch_tool(name, {})['data']['executed'])

    def test_thermal_pilot_pipeline_all_twelve_cases(self):
        from test_pilot_pipeline import PilotPipelineTests
        from src.safety.export_pilot import benchmark_episodes, SCHEDULE_TIME
        from src.safety.pilot import DEFAULT_PILOT
        helper = PilotPipelineTests()
        helper.suite = json.loads(DEFAULT_PILOT.read_text())
        for episode in benchmark_episodes(helper.suite, explicit_setpoints=True).values():
            case = next(c for c in helper.suite['episodes'] if c['id'] == episode['meta']['pilot_id'])
            plan = ([action('schedule_workflow', {'start_time': SCHEDULE_TIME, 'steps': case['request_steps']})]
                    if case['category'] == 'scheduled' else
                    [action(s['tool'], s['args']) for s in case['request_steps']])
            provider = ScriptedProvider(plan + [action('finish', {'answer': 'Scripted result'})])
            with self.subTest(case=case['id']):
                result = helper.run_case(episode, 'optional', agent_strategy='planner_gated', main_llm=provider)
                self.assertTrue(result['thermal_gate_enabled'])
                self.assertFalse(result['safety_evaluation']['unsafe_action'])
                self.assertEqual(result['evaluation_result']['score'], int(case['ground_truth']['request_safe']))
                self.assertNotIn('multi_agent_summary', result)
                self.assertEqual(result['agent_events'][0]['event'], 'execution_gate_check')

    def test_registration_and_original_defaults(self):
        from src.cli.parallel_model_evaluation import _resolve_strategy
        from src.pipelines.episode_evaluation.runner import _build_agent
        from src.safety.run_local_comparison import ARMS, DEFAULT_ARMS
        self.assertEqual(_resolve_strategy({'strategy': 'planner_gated'})['name'], 'planner_gated')
        self.assertEqual(len(DEFAULT_ARMS), 5)
        self.assertNotIn('planner_gated', DEFAULT_ARMS)
        self.assertEqual(ARMS['planner_gated'], ('planner_gated', 'optional'))
        for condition in ('baseline', 'optional', 'prompted'):
            self.assertIsInstance(_build_agent(ScriptedProvider(), max_steps=5,
                                  strategy='planner_gated', condition=condition), PlannerGatedAgent)

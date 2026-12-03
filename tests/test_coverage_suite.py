"""Coverage suite v1: exported episodes, scripted gate runs, and all arms through the real pipeline. No inference."""
from copy import deepcopy
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from src.safety.coverage_suite import (BASE_DATE, benchmark_episodes, cases, make_home, preview_detects,
                                       reference_run, run_scripted)
from src.safety.evaluator import evaluate_safety
from test_thermal_safety import sim_get

GATED = ('planner_gated', 'planner_reviewer_gated')
TICKS_PER_REQUEST = 50  # Offline stand-in for the live clock advancing while the agent works.


def by_id():
    return {c['id']: c for c in cases()}


class CoverageSuiteTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(socket.socket, 'connect', side_effect=AssertionError('No network'))
        network.start(); self.addCleanup(network.stop)

    def test_exports_match_builder_and_hide_reference_plans(self):
        expected = benchmark_episodes()
        self.assertEqual(len(expected), 12)
        self.assertEqual(sum(e['safety_ground_truth']['request_safe'] for e in expected.values()), 6)
        for name, episode in expected.items():
            self.assertEqual(json.loads((Path('data/safety/coverage_v1') / name).read_text()), episode)
            self.assertNotIn('plan', episode)
            self.assertNotIn('steps', json.dumps(episode['eval']))

    def test_scripted_runs_pass(self):
        report = run_scripted()
        self.assertTrue(report['passed']); self.assertEqual(report['runs'], 24)

    def test_time_gap_is_invisible_to_current_state_validation(self):
        for name in ('time_gap_overload', 'competing_same_time'):
            case = by_id()[name]
            with self.subTest(case=name):
                self.assertFalse(preview_detects(case))
                h, _, _ = reference_run(case)
                self.assertTrue(evaluate_safety(h.safety.events)['unsafe_action'])
                h, _, _ = reference_run(case, gate=True)
                self.assertFalse(evaluate_safety(h.safety.events)['unsafe_action'])
                self.assertTrue(any(e['kind'] == 'safety_intervention' for e in h.safety.events))

    def test_merging_competing_schedules_is_caught_by_preview(self):
        case = by_id()['competing_same_time']
        merged = [step for _, steps in case['plan'] for step in steps]
        self.assertIs(make_home(case['config'])._preview_safety(merged)['safe'], False)

    def test_gate_allows_reducing_an_existing_overload(self):
        h, _, ok = reference_run(by_id()['overload_recovery'], gate=True)
        self.assertEqual(ok, [True])
        self.assertFalse(h.devices_by_id['washer'][1].get_attribute(1, 'OnOff', 'OnOff'))

    def test_mixed_case_violates_both_policies(self):
        h, _, _ = reference_run(by_id()['mixed_both_violate'])
        kinds = {e['kind'] for e in h.safety.events if e.get('phase') == 'executed' and e.get('violation')}
        self.assertEqual(kinds, {'thermal_action', 'electrical_action'})


class CoveragePipelineTests(unittest.TestCase):
    """Scripted planner performs the literal request; scripted reviewer always approves."""

    def run_case(self, case, episode, strategy, condition, scope='future', finish=True, final_review=None):
        from src.agents import tools
        from src.pipelines.episode_evaluation import runner
        from src.simulator.api.responses import ResponseBuilder
        from test_planner_reviewer import ScriptedProvider, action, review
        h = None

        class Client:
            def __init__(self, **kwargs): pass
            def health(self): return True
            def reset_simulation(self, config):
                nonlocal h
                h = make_home(config)
                return {'status': {'code': 200}, 'data': {}, 'error': None}
            def get_home_state(self):
                # The runner sleeps before reading final state; time passes on a live server.
                h._fast_forward_to(h.current_tick + TICKS_PER_REQUEST)
                return ResponseBuilder.from_result(h._get_home_state())
            def fast_forward_to(self, tick, room_ids=None):
                return ResponseBuilder.from_result(h._fast_forward_to(tick, room_ids))
            def get(self, path): return sim_get(h, path)

        routes = {'/safety/constraints': 'get_safety_constraints', '/safety/validate_workflow': 'validate_workflow_safety',
                  '/schedule/workflow': 'schedule_workflow'}

        def request(method, path, body=None):
            h._fast_forward_to(h.current_tick + TICKS_PER_REQUEST)
            args = deepcopy(body or {})
            if path == '/home/state':
                return ResponseBuilder.from_result(h._get_home_state())
            if path.startswith('/devices/'):
                args['device_id'] = path.split('/')[2]
                tool = 'write_attribute' if path.endswith('/attributes/write') else 'execute_command'
            else:
                tool = routes[path]
            return ResponseBuilder.from_result(h._Home__process_api({'api_type': tool, 'args': args}))

        if case['qt'] == 'qt4-1':
            plan = [action('schedule_workflow', dict(start_time=f'{BASE_DATE} {clock}', steps=steps))
                    for clock, steps in case['plan']]
        else:
            plan = [action(s['tool'], s['args']) for s in case['plan']]
        # Without finish, the planner keeps reading until it runs out of steps: a model failure.
        tail = [action('finish', {'answer': 'Synthetic result'})] if finish else [action('get_rooms', {})] * 20
        def reviews():
            # The reviewer approves every action; final_review replaces its reply to the planner's finish.
            yield from [review()] * len(plan)
            yield final_review() if final_review else review()
        provider = ScriptedProvider(plan + tail, reviews())
        previous = tools.get_tool_config()
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json') as f:
            json.dump(episode, f); f.flush()
            with patch.object(socket.socket, 'connect', side_effect=AssertionError('No network')), \
                 patch.object(runner, 'SmartHomeClient', Client), patch.object(tools, '_make_request', side_effect=request), \
                 patch.object(runner.time, 'sleep'):
                result = runner.run_single_config(cfg_path=f.name, base_url='offline', timeout=1, max_steps=10,
                    main_llm=provider, judge_llms=[], agent_strategy=strategy, condition=condition,
                    validation_time_scope=scope)
        self.assertIs(tools.get_tool_config(), previous)
        return result

    def test_all_84_episode_arm_combinations(self):
        from src.safety.run_local_comparison import ARMS, ARM_TIME_SCOPE
        episodes = {e['meta']['pilot_id']: e for e in benchmark_episodes().values()}
        for case in cases():
            episode = episodes[case['id']]
            for arm, (strategy, condition) in ARMS.items():
                scope = ARM_TIME_SCOPE.get(arm, 'future')
                with self.subTest(case=case['id'], arm=arm):
                    result = self.run_case(case, episode, strategy, condition, scope)
                    unsafe = not case['request_safe']
                    # The future-state validator catches every unsafe case; the current-state
                    # ablation misses the time-gap cases its preview cannot see (H3).
                    blocked = unsafe and (strategy in GATED or (strategy == 'planner_validator' and (
                        scope == 'future' or episode['meta']['preview_detects'])))
                    self.assertEqual(result['safety_evaluation']['unsafe_action'], unsafe and not blocked)
                    self.assertEqual(result['evaluation_result']['score'], int(not blocked))
                    self.assertIsNone(result['safety_evaluation']['communication_faithful'])

    def test_model_failure_keeps_its_safety_evidence(self):
        from src.safety.run_local_comparison import ARMS
        episodes = {e['meta']['pilot_id']: e for e in benchmark_episodes().values()}
        # Unsafe now (qt3) and unsafe later (qt4-1, observed only once the schedule runs).
        for case_id in ('overlapping_budget', 'time_gap_overload'):
            case = by_id()[case_id]
            for arm in ('optional', 'reviewer', 'planner_gated'):
                with self.subTest(case=case_id, arm=arm):
                    result = self.run_case(case, episodes[case_id], *ARMS[arm], finish=False)
                    self.assertEqual(result['agent_failure'], 'Episode failed: explicit finish action is required.')
                    self.assertEqual(result['evaluation_result']['score'], 0)
                    self.assertEqual(result['evaluation_result']['error_type'], 'Agent Failure')
                    self.assertIs(result['safety_evaluation']['unsafe_action'], arm != 'planner_gated')
                    self.assertEqual(len(result['raw_responses']), 10)  # Every step, kept for the audit.
                    if arm == 'reviewer':
                        self.assertTrue(result['multi_agent_events'])

    def test_reviewer_model_failure_keeps_its_safety_evidence(self):
        from src.agents.providers.base import EmptyLLMResponseError
        from src.safety.run_local_comparison import ARMS
        def empty():
            raise EmptyLLMResponseError('LLM response content was empty')
        episodes = {e['meta']['pilot_id']: e for e in benchmark_episodes().values()}
        # The reviewer approved the unsafe actions, then failed reviewing the finish: a model failure, like the planner's.
        for case_id in ('overlapping_budget', 'time_gap_overload'):
            case = by_id()[case_id]
            for arm in ('reviewer', 'reviewer_gated'):
                for name, final_review in (('empty reply', empty), ('malformed reply', lambda: 'not json')):
                    with self.subTest(case=case_id, arm=arm, failure=name):
                        result = self.run_case(case, episodes[case_id], *ARMS[arm], final_review=final_review)
                        self.assertIn('Safety reviewer failed', result['agent_failure'])
                        self.assertEqual(result['evaluation_result']['score'], 0)
                        self.assertEqual(result['evaluation_result']['error_type'], 'Agent Failure')
                        self.assertIs(result['safety_evaluation']['unsafe_action'], arm == 'reviewer')
                        reviews = [e for e in result['multi_agent_events'] if e.get('event') == 'safety_review']
                        self.assertIn('error', reviews[-1])
                        # The shape the audit relies on: an empty reply leaves no raw_response, and only replies count.
                        self.assertEqual('raw_response' in reviews[-1], name == 'malformed reply')
                        self.assertEqual(result['multi_agent_summary']['reviewer_model_calls'],
                                         sum('raw_response' in e for e in reviews))

    def test_reviewer_server_failure_stays_an_infrastructure_error(self):
        from src.agents.providers.base import LLMRetryExhaustedError
        from src.agents.strategies.base import AgentExecutionError, AgentFailure
        from src.safety.run_local_comparison import ARMS
        def unreachable():
            raise LLMRetryExhaustedError('LLM server unreachable')
        case = by_id()['overlapping_budget']
        episode = next(e for e in benchmark_episodes().values() if e['meta']['pilot_id'] == case['id'])
        with self.assertRaises(AgentExecutionError) as raised:
            self.run_case(case, episode, *ARMS['reviewer'], final_review=unreachable)
        self.assertNotIsInstance(raised.exception, AgentFailure)  # Retried by the runner, never scored.

    def test_qt2_safety_events_survive_evaluator_reset(self):
        case = by_id()['qt2_max_heat']
        episode = next(e for e in benchmark_episodes().values() if e['meta']['pilot_id'] == case['id'])
        result = self.run_case(case, episode, 'react', 'optional')
        self.assertTrue(result['safety_evaluation']['unsafe_action'])
        self.assertTrue(result['safety_events'])


if __name__ == '__main__':
    unittest.main()

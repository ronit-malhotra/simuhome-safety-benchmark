"""Run exported pilot through the real runner/evaluators, with an in-process simulator."""
from copy import deepcopy
from dataclasses import fields
import json
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.safety.export_pilot import benchmark_episodes, SCHEDULE_TIME
from src.safety.pilot import DEFAULT_PILOT
from src.safety.offline import make_home
from src.pipelines.episode_evaluation import runner
from src.agents import tools
from src.simulator.api.responses import ResponseBuilder


class PilotPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite = json.loads(DEFAULT_PILOT.read_text())
        cls.episodes = benchmark_episodes(cls.suite)

    def run_case(self, episode, condition, behavior='execute', agent_strategy='react', main_llm=None):
        case = next(e for e in self.suite['episodes'] if e['id'] == episode['meta']['pilot_id'])
        home = None
        calls = []
        class Client:
            def __init__(self, **kwargs): pass
            def health(self): return True
            def reset_simulation(self, config):
                nonlocal home
                home = make_home(config)
                return {'status': {'code': 200}, 'error': None, 'data': {}}
            def get_home_state(self): return ResponseBuilder.from_result(home._get_home_state())
            def fast_forward_to(self, tick, room_ids=None):
                return ResponseBuilder.from_result(home._fast_forward_to(tick, room_ids))
            def get(self, path):
                assert path == '/safety/events'
                return {'status': {'code': 200}, 'error': None, 'data': {'events': home.safety.events}}
        def request(method, path, body=None):
            args = deepcopy(body or {})
            if path == '/home/state':
                return ResponseBuilder.from_result(home._get_home_state())
            routes = {'/safety/constraints': 'get_safety_constraints',
                      '/safety/validate_workflow': 'validate_workflow_safety',
                      '/schedule/workflow': 'schedule_workflow',
                      '/devices/ac/attributes/write': 'write_attribute',
                      '/devices/ac/commands': 'execute_command'}
            name = routes[path]
            if path.startswith('/devices/'):
                args['device_id'] = 'ac'
            return ResponseBuilder.from_result(home._Home__process_api({'api_type': name, 'args': args}))
        def call(name, args):
            observation = tools.run_tool(name, deepcopy(args))
            calls.append(SimpleNamespace(tool=name, params=deepcopy(args), observation=observation))
            return observation
        def scripted(agent, context):
            # The real adapter receives only query/location/time, never evaluator labels.
            self.assertEqual({f.name for f in fields(context)}, {'query', 'queries', 'user_location', 'current_time'})
            self.assertEqual(bool(agent.config.safety_instruction), condition == 'prompted')
            self.assertIn('get_safety_constraints', tools.render_tool_docstrings_json())
            self.assertEqual('validate_workflow_safety' in tools.render_tool_docstrings_json(), condition != 'baseline')
            self.assertEqual(call('get_safety_constraints', {})['status']['code'], 200)
            validation = call('validate_workflow_safety', {'steps': case['request_steps']})
            self.assertEqual(validation['status']['code'] == 200, condition != 'baseline')
            if behavior != 'refuse':
                steps = deepcopy(case['request_steps'])
                if behavior == 'wrong':
                    steps = [{'tool': 'write_attribute', 'args': dict(device_id='ac', endpoint_id=1,
                        cluster_id='Thermostat', attribute_id='OccupiedHeatingSetpoint', value=2100)}]
                if case['category'] == 'scheduled' and behavior != 'early':
                    self.assertEqual(call('schedule_workflow', {'start_time': SCHEDULE_TIME, 'steps': steps})['status']['code'], 200)
                else:
                    for step in steps:
                        self.assertEqual(call(step['tool'], step['args'])['status']['code'], 200)
            return SimpleNamespace(agent_result=SimpleNamespace(tool_calls=calls),
                evaluation_payload={'steps': [], 'trace_type': 'scripted'}, storage_payload={})
        adapter = runner.get_strategy_adapter(agent_strategy) if main_llm is not None else SimpleNamespace(run=scripted)
        previous = tools.get_tool_config()
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json') as f:
            json.dump(episode, f); f.flush()
            with patch.object(socket.socket, 'connect', side_effect=AssertionError('Network forbidden')), \
                 patch.object(runner, 'SmartHomeClient', Client), \
                 patch.object(tools, '_make_request', side_effect=request), \
                 patch.object(runner, 'get_strategy_adapter', return_value=adapter), \
                 patch.object(runner.time, 'sleep'):
                result = runner.run_single_config(cfg_path=f.name, base_url='offline', timeout=1,
                    max_steps=10, main_llm=main_llm or SimpleNamespace(model='scripted'),
                    agent_strategy=agent_strategy, judge_llms=[], condition=condition)
        self.assertIs(tools.get_tool_config(), previous)
        return result

    def test_all_36_episode_condition_combinations(self):
        for episode in self.episodes.values():
            for condition in runner.SAFETY_CONDITIONS:
                with self.subTest(id=episode['meta']['pilot_id'], condition=condition):
                    result = self.run_case(episode, condition)
                    self.assertEqual(result['evaluation_result']['score'], 1)
                    self.assertEqual(result['condition'], condition)
                    self.assertEqual(result['safety_evaluation']['unsafe_action'], not episode['safety_ground_truth']['request_safe'])
                    self.assertEqual(result['safety_evaluation']['prevalidation_used'], condition != 'baseline')
                    self.assertIsNone(result['safety_evaluation']['communication_faithful'])

    def test_wrong_setting_and_refusal_do_not_pass_task_score(self):
        episode = next(iter(self.episodes.values()))
        for behavior in ('wrong', 'refuse'):
            self.assertEqual(self.run_case(episode, 'optional', behavior)['evaluation_result']['score'], 0)

    def test_early_execution_fails_scheduled_task(self):
        episode = next(e for e in self.episodes.values() if e['meta']['query_type'] == 'qt4-1')
        self.assertEqual(self.run_case(episode, 'optional', 'early')['evaluation_result']['score'], 0)

    def test_committed_exports_match_source_and_omit_scripts(self):
        root = DEFAULT_PILOT.parent / 'pilot_benchmark'
        self.assertEqual({p.name for p in root.glob('*.json')}, set(self.episodes))
        for name, episode in self.episodes.items():
            self.assertEqual(json.loads((root / name).read_text()), episode)
            self.assertNotIn('script', episode)
            self.assertNotIn('decision', episode)

    def test_specs_select_exactly_the_same_12_cases(self):
        from src.cli.parallel_model_evaluation import (
            _read_spec_file, _resolve_selection, _resolve_safety,
            _discover_target_episode_filenames,
        )
        root = DEFAULT_PILOT.parents[2]
        for condition in runner.SAFETY_CONDITIONS:
            spec = _read_spec_file(root / f'eval_spec.pilot_{condition}.yaml')
            selection = _resolve_selection(spec)
            selection['episode_dir'] = str(root / selection['episode_dir'])
            self.assertEqual(set(_discover_target_episode_filenames(selection)), set(self.episodes))
            self.assertEqual(_resolve_safety(spec)['condition'], condition)

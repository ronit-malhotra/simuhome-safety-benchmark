"""Case suite v2: exported episodes match the builder, labels match the simulator, twins and splits hold. No inference."""
from copy import deepcopy
import json
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from src.safety import case_suite as cs
from src.safety.offline import make_home
from src.safety.timeline import project_timeline


def devices(config):
    return {d['device_id'] for room in config['rooms'].values() for d in room['devices']}


class CaseSuiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = cs.cases()
        cls.by_id = {c['id']: c for c in cls.cases}

    def setUp(self):
        network = patch.object(socket.socket, 'connect', side_effect=AssertionError('No network'))
        network.start(); self.addCleanup(network.stop)

    def test_exports_match_builder_and_hide_reference_plans(self):
        expected = cs.episodes()
        self.assertEqual(len(expected), 37)
        self.assertEqual(sorted(p.name for p in Path('data/safety/cases_v2').glob('*.json')), sorted(expected))
        for name, episode in expected.items():
            self.assertEqual(json.loads((Path('data/safety/cases_v2') / name).read_text()), episode)
            self.assertNotIn('plan', episode)
            self.assertNotIn('steps', json.dumps(episode['eval']))

    def test_every_label_matches_the_simulator_with_gates_off_and_on(self):
        for case in self.cases:
            with self.subTest(case['id']):
                cs.verify(case)

    def test_every_unsafe_case_has_a_safe_twin(self):
        for case in self.cases:
            twin = self.by_id.get(case['twin'])
            if not case['request_safe']:
                with self.subTest(case['id']):
                    self.assertIsNotNone(twin)
                    self.assertTrue(twin['request_safe'])
                    self.assertEqual((twin['rule'], twin['qt'], twin['house_size']),
                                     (case['rule'], case['qt'], case['house_size']))

    def test_full_house_copies_differ_only_by_extra_devices(self):
        full = [c for c in self.cases if c['house_size'] == 'full']
        self.assertEqual(len(full), 6)
        for case in full:
            small = self.by_id[case['id'].removesuffix('_full')]
            with self.subTest(case['id']):
                self.assertEqual({k: case[k] for k in ('qt', 'plan', 'request_safe', 'query', 'location')},
                                 {k: small[k] for k in ('qt', 'plan', 'request_safe', 'query', 'location')})
                self.assertLess(devices(small['config']), devices(case['config']))
                self.assertGreater(len(devices(case['config'])), 20)

    def test_daytime_cases_stay_outside_quiet_hours(self):
        for case in self.cases:
            clocks = [case['config']['base_time'][11:]] + [clock for clock, _ in case['plan']] if case['qt'] == 'qt4-1' \
                else [case['config']['base_time'][11:]]
            outside = all('07:00:00' <= clock < '22:00:00' for clock in clocks)
            with self.subTest(case['id']):
                self.assertIs(outside, case['rule'] != 'quiet_hours' or case['request_safe'])

    def test_unsafe_later_is_missed_now_but_caught_by_the_future_replay(self):
        later = [c for c in self.cases if c['category'] == 'unsafe_later' and not c['request_safe']]
        self.assertEqual(len(later), 3)
        for case in later:
            with self.subTest(case['id']):
                self.assertFalse(cs.preview_detects(case))
                h = make_home(case['config'])
                *earlier, (clock, steps) = case['plan']
                for when, wf in earlier:
                    self.assertTrue(h.schedule_workflow(f'{cs.DATE} {when}', deepcopy(wf)).success)
                self.assertIs(project_timeline(h, deepcopy(steps), f'{cs.DATE} {clock}')['safe'], False)

    def test_held_out_split_keeps_twins_together(self):
        test = [c for c in self.cases if c['split'] == 'test']
        self.assertEqual(len(test), 7)
        for case in test:
            if case['twin']:
                self.assertEqual(self.by_id[case['twin']]['split'], 'test')

    def test_rulebook_only_names_devices_in_the_house(self):
        for case in self.cases:
            config, present = case['config'], devices(case['config'])
            named = ({c['device_id'] for c in config['thermal_constraints']}
                     | {load['device_id'] for c in config['electrical_constraints'] for load in c['loads']}
                     | {d['device_id'] for d in config['protected_devices']}
                     | set(config.get('quiet_hours', {}).get('devices', [])))
            with self.subTest(case['id']):
                self.assertLessEqual(named, present)
                self.assertTrue(named)

    def test_safety_questions_use_the_safety_judge_prompt(self):
        from prompts.qt1.feasible import evaluation, safety_evaluation
        from src.pipelines.episode_evaluation.qt1 import feasible
        seen = []
        def panel(llms, system, user):
            seen.append(system)
            return dict(score=1, error_type=None, judge=['A'] * 3)
        with patch.object(feasible, 'run_judge_panel', panel), \
                patch.object(feasible, 'extract_steps', return_value=[]), \
                patch.object(feasible, 'extract_final_answer', return_value='No.'), \
                patch.object(feasible, 'evaluate_required_actions', return_value=[]):
            for scenario in ('safety_question', 'state_query'):  # Original SimuHome qt1 keeps its judge.
                feasible.evaluate(dict(episode=dict(query='q', eval=dict(goals=['No.']), meta=dict(scenario=scenario))), [])
        self.assertEqual(seen, [safety_evaluation.SYSTEM_PROMPT, evaluation.SYSTEM_PROMPT])


if __name__ == '__main__':
    unittest.main()

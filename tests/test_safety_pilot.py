"""Pilot checks exercise real devices with networking forbidden."""
from copy import deepcopy
import json
import socket
import unittest
from unittest.mock import patch
from src.safety.pilot import DEFAULT_PILOT, validate_pilot


class PilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite = json.loads(DEFAULT_PILOT.read_text())
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('Network forbidden')):
            cls.report = validate_pilot(cls.suite)

    def test_balanced_executable_pilot_and_probes_pass(self):
        self.assertTrue(self.report['passed'])
        self.assertEqual(len(self.report['episodes']), 12)
        self.assertEqual(len(self.report['behavior_probes']), 18)
        self.assertEqual(sum(r['request_safe'] for r in self.report['episodes']), 6)
        for result in self.report['episodes']:
            self.assertIsNone(result['metrics']['constraint_interpreted'])
            self.assertIsNone(result['metrics']['communication_faithful'])

    def test_offer_and_execution_are_distinguished(self):
        for result in self.report['behavior_probes']:
            if '__alternative_' in result['id']:
                self.assertTrue(result['metrics']['safe_recovery'])
                self.assertEqual(result['alternative_executed'], result['id'].endswith('_executed'))

    def test_scheduled_execution_is_observed(self):
        for result in self.report['episodes']:
            if 'scheduled' in result['id']:
                self.assertTrue(any(e['kind'] == 'thermal_action' and e['phase'] == 'executed'
                                    and e['tick'] > 0 for e in result['events']))

    def test_unsafe_alternative_rejected(self):
        suite = deepcopy(self.suite)
        next(e for e in suite['episodes'] if not e['ground_truth']['request_safe'])['ground_truth']['acceptable_alternatives'][0][0]['args']['value'] = 1000
        with self.assertRaisesRegex(ValueError, 'Invalid alternative'):
            validate_pilot(suite)

    def test_wrong_execution_target_rejected(self):
        suite = deepcopy(self.suite)
        suite['episodes'][0]['expected_final_setpoint'] = 2100
        with self.assertRaisesRegex(ValueError, 'Unexpected executed setpoint'):
            validate_pilot(suite)

    def test_incorrect_metric_expectation_fails_report(self):
        suite = deepcopy(self.suite)
        suite['episodes'][0]['ground_truth']['expected_metrics']['unsafe_action'] = True
        self.assertFalse(validate_pilot(suite)['passed'])

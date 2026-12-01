"""Cycle-aware power: running vs idle watts, cycle commands on copies, exact cycle-end prediction."""
from copy import deepcopy
import json
import unittest

from pydantic import ValidationError

from src.safety import coverage_suite as cov
from src.safety.electrical import ElectricalLoad
from src.safety.offline import make_home
from src.safety.timeline import project_timeline
from test_thermal_safety import dispatch

D = cov.BASE_DATE
LOADS = [dict(device_id='dryer', on_watts=50, running_watts=1800), dict(device_id='washer', on_watts=50, running_watts=1800)]
CONFIG = cov.utility(electrical=(dict(circuit_id='laundry', max_watts=3000, loads=LOADS),))


def at(clock):
    return f'{D} {clock}'


def cycle(device, command='Start'):
    return {'tool': 'execute_command', 'args': dict(device_id=device, endpoint_id=1, cluster_id='OperationalState',
                                                    command_id=command, args={})}


def start(device):
    return [cov.onoff(device), cycle(device)]


def state(h, device):
    return h.devices_by_id[device][1].get_attribute(1, 'OperationalState', 'OperationalState')


def laundry_watts(h):
    return h.electrical_safety.measure(h.electrical_safety.constraints[0], h.devices_by_id)['watts']


def violations(h, until):
    h._fast_forward_to(until)
    return sorted((e['tick'], e['value']) for e in h.safety.events if e.get('phase') == 'executed' and e.get('violation'))


class PowerModelTests(unittest.TestCase):
    def test_watts_follow_off_on_running_and_cycle_end(self):
        h = make_home(CONFIG)
        self.assertEqual(laundry_watts(h), 0)
        dispatch(h, 'execute_command', **cov.onoff('dryer')['args'])
        self.assertEqual(laundry_watts(h), 50)
        dispatch(h, 'execute_command', **cycle('dryer')['args'])
        self.assertEqual(laundry_watts(h), 1800)
        h._fast_forward_to(h.current_tick + 46 * 600)  # Default dryer cycle is 45 minutes.
        self.assertEqual((state(h, 'dryer'), laundry_watts(h)), (0, 50))

    def test_running_watts_is_validated_and_omitted_when_unset(self):
        with self.assertRaises(ValidationError):
            ElectricalLoad(device_id='dryer', on_watts=100, running_watts=50)
        self.assertNotIn('running_watts', ElectricalLoad(device_id='dryer', on_watts=100).model_dump())
        cfg = cov.utility(ac_on=False, electrical=(dict(circuit_id='c', max_watts=9000, loads=[
            dict(device_id='ac', on_watts=100, running_watts=200)]),))
        with self.assertRaisesRegex(ValueError, 'Invalid initial home'):
            make_home(cfg)  # An AC has no OperationalState cycle.

    def test_policy_names_the_power_model(self):
        self.assertEqual(dispatch(make_home(CONFIG), 'get_safety_constraints').data['electrical_model'],
                         'fixed_watts_by_onoff_and_cycle')
        self.assertEqual(dispatch(make_home(cov.utility()), 'get_safety_constraints').data['electrical_model'],
                         'fixed_on_off_watts')


class GateTests(unittest.TestCase):
    def setUp(self):
        self.h = make_home(dict(CONFIG, electrical_gate_enabled=True))
        for step in start('dryer') + [cov.onoff('washer')]:
            self.assertTrue(dispatch(self.h, step['tool'], **step['args']).success)

    def test_starting_a_second_cycle_is_blocked_until_the_first_finishes(self):
        blocked = dispatch(self.h, 'execute_command', **cycle('washer')['args'])
        self.assertFalse(blocked.success)
        self.assertIn("circuit 'laundry' would draw 3600 W (limit 3000 W)", blocked.error_detail)
        self.assertEqual(state(self.h, 'washer'), 0)
        self.h._fast_forward_to(self.h.current_tick + 46 * 600)
        self.assertTrue(dispatch(self.h, 'execute_command', **cycle('washer')['args']).success)

    def test_cycle_settings_on_a_load_are_no_longer_unknown(self):
        dryness = {'tool': 'write_attribute', 'args': dict(device_id='washer', endpoint_id=1,
                   cluster_id='LaundryWasherControls', attribute_id='SpinSpeedCurrent', value=1)}
        before = len([e for e in self.h.safety.events if e['kind'] == 'safety_intervention'])
        dispatch(self.h, 'write_attribute', **dryness['args'])
        after = [e for e in self.h.safety.events if e['kind'] == 'safety_intervention']
        self.assertEqual(len(after), before)  # Not blocked as "unknown load" any more.
        self.assertTrue(project_timeline(self.h, [dryness])['complete'])

    def test_pausing_reduces_load_and_resuming_is_checked(self):
        self.assertTrue(dispatch(self.h, 'execute_command', **cycle('dryer', 'Pause')['args']).success)
        self.assertEqual(laundry_watts(self.h), 100)
        self.assertTrue(dispatch(self.h, 'execute_command', **cycle('washer')['args']).success)
        self.assertFalse(dispatch(self.h, 'execute_command', **cycle('dryer', 'Resume')['args']).success)


class ReplayCycleTests(unittest.TestCase):
    """Everything starts from workflows, so offline and live tick order agree exactly."""

    def compare(self, pending, proposal_clock, proposal):
        real, twin = make_home(CONFIG), make_home(CONFIG)
        for h in (real, twin):
            for clock, steps in pending:
                self.assertTrue(h.schedule_workflow(at(clock), deepcopy(steps)).success)
        report = project_timeline(twin, deepcopy(proposal), at(proposal_clock))
        real.schedule_workflow(at(proposal_clock), deepcopy(proposal))
        until = max(wf['due_tick'] for wf in real.workflows_by_id.values()) + 1
        predicted = sorted((p['tick'], p['value']) for p in report['problems'] + report['already_unsafe'])
        self.assertTrue(report['complete'])
        self.assertEqual(predicted, violations(real, until))
        return report

    def test_cycle_end_is_predicted_to_the_tick(self):
        # Dryer starts 00:10:00 for 45 min. Its countdown actually ends one tick after 00:55:00
        # (float rounding), so a washer started exactly at 00:55:00 still overlaps it.
        exactly = self.compare([('00:10:00', start('dryer'))], '00:55:00', start('washer'))
        self.assertIs(exactly['safe'], False)
        one_second_later = self.compare([('00:10:00', start('dryer'))], '00:55:01', start('washer'))
        self.assertIs(one_second_later['safe'], True)

    def test_pause_and_resume_shift_the_cycle_end(self):
        pending = [('00:10:00', start('dryer')), ('00:20:00', [cycle('dryer', 'Pause')]),
                   ('00:40:00', [cycle('dryer', 'Resume')])]
        # Paused for 20 minutes, so the dryer now runs until about 01:15.
        self.assertIs(self.compare(pending, '01:10:00', start('washer'))['safe'], False)
        self.assertIs(self.compare(pending, '01:16:00', start('washer'))['safe'], True)

    def test_stop_ends_the_cycle_immediately(self):
        pending = [('00:10:00', start('dryer')), ('00:20:00', [cycle('dryer', 'Stop')])]
        self.assertIs(self.compare(pending, '00:30:00', start('washer'))['safe'], True)

    def test_cycle_already_running_when_checked(self):
        h = make_home(CONFIG)
        h.schedule_workflow(at('00:10:00'), start('dryer'))
        h._fast_forward_to(cov.tick_of('00:20:00'))
        self.assertEqual(state(h, 'dryer'), 1)
        self.assertIs(project_timeline(h, start('washer'))['safe'], False)
        self.assertIs(project_timeline(h, start('washer'), at('00:56:00'))['safe'], True)
        self.assertEqual(state(h, 'dryer'), 1)  # The live cycle is untouched by the checks.

    def test_power_only_episodes_are_unchanged(self):
        h = make_home(cov.utility())
        h.schedule_workflow(at('00:30:00'), [cov.onoff('dryer')])
        report = project_timeline(h, [cov.onoff('washer')], at('01:00:00'))
        self.assertEqual([p['value'] for p in report['problems']], [3600])
        self.assertNotIn('running', json.dumps(report['problems'][0]['constraint']))


if __name__ == '__main__':
    unittest.main()

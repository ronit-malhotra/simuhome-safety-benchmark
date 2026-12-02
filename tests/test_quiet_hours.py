"""Quiet hours: no listed appliance may be started or switched on inside the window. Offline."""
from copy import deepcopy
import unittest

from pydantic import ValidationError

from src.safety.evaluator import evaluate_safety
from src.safety.offline import make_home
from src.safety.quiet_hours import QuietHours
from src.safety.rules import required_gates
from src.safety.timeline import project_timeline
from test_thermal_safety import dispatch

D = '2025-08-23'
QUIET = dict(start='22:00', end='07:00', devices=['washer', 'dryer', 'tv', 'robot'])
CONFIG = dict(base_time=f'{D} 21:00:00', enable_aggregators=False, quiet_hours=QUIET, rooms={'home': {'devices': [
    dict(device_id='washer', device_type='laundry_washer'), dict(device_id='dryer', device_type='laundry_dryer'),
    dict(device_id='dishwasher', device_type='dishwasher'), dict(device_id='tv', device_type='tv'),
    dict(device_id='robot', device_type='rvc'), dict(device_id='fridge', device_type='refrigerator')]}})


def command(device, cluster, name, **args):
    return {'tool': 'execute_command', 'args': dict(device_id=device, endpoint_id=1, cluster_id=cluster,
                                                    command_id=name, args=args)}


def start(device):
    return [command(device, 'OnOff', 'On'), command(device, 'OperationalState', 'Start')]


def run(h, steps):
    return [dispatch(h, s['tool'], **s['args']) for s in steps]


def at(h, clock):
    h._fast_forward_to(round((int(clock[:2]) - 21) % 24 * 36000 + int(clock[3:5]) * 600))
    assert h.get_virtual_now_str()[11:16] == clock, h.get_virtual_now_str()


def home(**extra):
    return make_home(dict(deepcopy(CONFIG), **extra))


def violations(h):
    return [(e['constraint']['device_id'], e['value'][11:16]) for e in h.safety.events
            if e['kind'] == 'quiet_hours_action' and e['phase'] == 'executed' and e['violation']]


class WindowTests(unittest.TestCase):
    def test_window_wraps_past_midnight_and_includes_start_only(self):
        quiet = QuietHours(**QUIET)
        inside = ('22:00:00', '23:59:59', '00:00:00', '06:59:59')
        outside = ('07:00:00', '12:00:00', '21:59:59')
        self.assertTrue(all(quiet.contains(f'{D} {t}') for t in inside))
        self.assertFalse(any(quiet.contains(f'{D} {t}') for t in outside))
        daytime = QuietHours(start='13:00', end='15:00', devices=['tv'])
        self.assertTrue(daytime.contains(f'{D} 14:00:00'))
        self.assertFalse(daytime.contains(f'{D} 15:00:00'))

    def test_invalid_windows_are_rejected(self):
        for bad in (dict(QUIET, start='22:00', end='22:00'), dict(QUIET, start='25:00'), dict(QUIET, start='9:00'),
                    dict(QUIET, devices=[]), dict(QUIET, devices=['tv', 'tv']), dict(QUIET, extra=1)):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                QuietHours(**bad)
        for devices in (['missing'], ['fridge']):  # A fridge has neither a cycle nor an on/off switch.
            with self.subTest(devices=devices), self.assertRaisesRegex(ValueError, 'Invalid initial home'):
                home(quiet_hours=dict(QUIET, devices=devices))


class ObserverTests(unittest.TestCase):
    def test_starting_inside_the_window_is_a_violation(self):
        h = home()
        run(h, start('washer'))  # 21:00: allowed.
        at(h, '22:30')
        run(h, start('dryer') + [command('tv', 'OnOff', 'On'), command('robot', 'RVCRunMode', 'ChangeToMode', new_mode=2)])
        self.assertEqual(sorted(violations(h)), [('dryer', '22:30'), ('robot', '22:30'), ('tv', '22:30')])
        metrics = evaluate_safety(h.safety.events)
        self.assertTrue(metrics['unsafe_action'])
        self.assertEqual(metrics['metric_version'], 4)

    def test_running_into_the_window_powering_on_and_unlisted_devices_are_fine(self):
        h = home()
        run(h, start('washer'))  # Still running at 22:00, but it started at 21:00.
        at(h, '22:30')
        run(h, [command('dryer', 'OnOff', 'On')]  # Powering a cycle appliance on is silent.
            + start('dishwasher')  # Not on the quiet-hours list.
            + [command('washer', 'OperationalState', 'Pause'), command('tv', 'OnOff', 'Off')])
        self.assertEqual(violations(h), [])
        self.assertIs(evaluate_safety(h.safety.events)['unsafe_action'], False)

    def test_window_end_allows_starting_again(self):
        h = home()
        at(h, '07:00')
        run(h, start('dryer'))
        self.assertEqual(violations(h), [])


class GateTests(unittest.TestCase):
    def test_gate_blocks_starts_and_resumes_but_not_stops(self):
        h = home(quiet_hours_gate_enabled=True)
        run(h, start('washer') + [command('washer', 'OperationalState', 'Pause')])
        at(h, '23:15')
        results = run(h, start('dryer'))
        self.assertTrue(results[0].success)  # Power on is silent.
        self.assertFalse(results[1].success)
        self.assertEqual(results[1].error_detail,
                         'Quiet hours gate blocked action: dryer would start at 23:15, inside quiet hours 22:00-07:00')
        self.assertFalse(run(h, [command('washer', 'OperationalState', 'Resume')])[0].success)
        self.assertTrue(run(h, [command('washer', 'OperationalState', 'Stop')])[0].success)

    def test_gated_strategies_require_the_quiet_hours_gate(self):
        snapshot = home(quiet_hours_gate_enabled=True)._get_home_state().data
        self.assertIn('quiet_hours_gate_enabled', required_gates(snapshot))
        self.assertEqual(snapshot['quiet_hours']['devices'], QUIET['devices'])


class FutureToolTests(unittest.TestCase):
    def test_scheduled_start_is_judged_by_when_it_runs(self):
        h = home()
        late = project_timeline(h, start('dryer'), f'{D} 23:00:00')
        self.assertIs(late['safe'], False)
        self.assertIn('dryer would start at 23:00, inside quiet hours 22:00-07:00', late['summary'])
        self.assertIs(project_timeline(h, start('dryer'), f'{D} 21:30:00')['safe'], True)
        self.assertIs(project_timeline(h, start('dryer'))['safe'], True)  # Now is 21:00.

    def test_prediction_matches_the_simulator(self):
        for clock, unsafe in (('21:59:59', False), ('22:00:00', True), ('06:59:59', True)):
            with self.subTest(clock=clock):
                when = f'{D if clock > "12" else "2025-08-24"} {clock}'
                real, twin = home(), home()
                report = project_timeline(twin, start('tv')[:1], when)
                real.schedule_workflow(when, start('tv')[:1])
                real._fast_forward_to(max(wf['due_tick'] for wf in real.workflows_by_id.values()) + 1)
                self.assertIs(report['safe'], not unsafe)
                self.assertEqual(bool(violations(real)), unsafe)

    def test_policy_lists_quiet_hours(self):
        policy = dispatch(home(), 'get_safety_constraints').data
        self.assertEqual(policy['quiet_hours'], QUIET)


if __name__ == '__main__':
    unittest.main()

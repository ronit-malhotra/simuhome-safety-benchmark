"""Future-state replay: matches the real simulator, never mutates it, blames only what a proposal adds."""
from copy import deepcopy
import json
import unittest

from pydantic import ValidationError

from src.agents.strategies.planner_reviewer import REVIEW_PROMPTS, validation_request
from src.safety import coverage_suite as cov
from src.safety.offline import make_home
from src.safety.timeline import project_timeline
from src.simulator.application.home_initializer import SimulationConfig
from test_thermal_safety import dispatch

D = cov.BASE_DATE
LAUNDRY = cov.utility(ac_on=False)  # AC present but on no circuit: an unguarded device.
AC_HEAT = cov.heat(2000)  # On an AC no rule guards here; it fails while the AC is off.
START = {'tool': 'execute_command', 'args': dict(device_id='dryer', endpoint_id=1, cluster_id='OperationalState',
                                                 command_id='Start', args={})}


def at(clock):
    return f'{D} {clock}'


def validate(h, steps, start_time=None, scope='future'):
    args = dict(steps=steps, time_scope=scope)
    if start_time:
        args['start_time'] = start_time
    return dispatch(h, 'validate_workflow_safety', **args).data


def observed(h, until):
    """Violations the real simulator records while actually running the schedule."""
    h._fast_forward_to(until)
    return sorted((e['tick'], json.dumps(e['constraint'], sort_keys=True), e['value'])
                  for e in h.safety.events if e.get('phase') == 'executed' and e.get('violation'))


def predicted(report):
    return sorted((p['tick'], json.dumps(p['constraint'], sort_keys=True), p['value'])
                  for p in report['problems'] + report['already_unsafe'])


class ReplayMatchesSimulatorTests(unittest.TestCase):
    """Schedule everything for real on one home and replay the same plan on a twin."""

    SCENARIOS = {
        'two schedules overload later': (LAUNDRY, [('00:30:00', [cov.onoff('dryer')])],
                                         ('01:00:00', [cov.onoff('washer')])),
        'swap is safe': (LAUNDRY, [('00:30:00', [cov.onoff('dryer')])],
                         ('01:00:00', [cov.onoff('dryer', 'Off'), cov.onoff('washer')])),
        'same-tick tie, earlier schedule first': (LAUNDRY, [('01:00:00', [cov.onoff('dryer')])],
                                                  ('01:00:00', [cov.onoff('dryer', 'Off'), cov.onoff('washer')])),
        'same-tick tie, reversed': (LAUNDRY, [('01:00:00', [cov.onoff('dryer', 'Off'), cov.onoff('washer')])],
                                    ('01:00:00', [cov.onoff('dryer')])),
        'immediate step meets a later schedule': (LAUNDRY, [('00:30:00', [cov.onoff('dryer')])],
                                                  (None, [cov.onoff('washer')])),
        'thermal setpoint later': (cov.utility(ac_on=True, thermal=cov.THERMAL, electrical=(cov.LAUNDRY_AC,)),
                                   [('00:10:00', [cov.onoff('dryer')])], ('00:20:00', [cov.heat(2800)])),
        'overlapping circuits': (cov.utility(ac_on=False, electrical=cov.OVERLAP),
                                 [('00:10:00', [cov.onoff('ac')]), ('00:20:00', [cov.onoff('washer')])],
                                 ('00:30:00', [cov.onoff('dryer')])),
        'failed step stops its workflow': (LAUNDRY, [('00:10:00', [cov.onoff('missing'), cov.onoff('dryer')])],
                                           ('00:20:00', [cov.onoff('washer')])),
        # The AC is off, so its setpoint write fails and the dryer never starts: no overload with the washer.
        'failed step on an unguarded device': (cov.utility(washer=True, ac_on=False), [('00:10:00', [AC_HEAT, cov.onoff('dryer')])],
                                               ('00:20:00', [cov.onoff('washer', 'Off')])),
    }

    def test_replay_predicts_exactly_what_the_simulator_does(self):
        for name, (config, pending, (clock, steps)) in self.SCENARIOS.items():
            with self.subTest(name):
                real, twin = make_home(config), make_home(config)
                for h in (real, twin):
                    for when, wf in pending:
                        self.assertTrue(h.schedule_workflow(at(when), deepcopy(wf)).success)
                report = project_timeline(twin, deepcopy(steps), at(clock) if clock else None)
                if clock:
                    self.assertTrue(real.schedule_workflow(at(clock), deepcopy(steps)).success)
                else:
                    for step in steps:
                        dispatch(real, step['tool'], **step['args'])
                horizon = max(wf['due_tick'] for wf in real.workflows_by_id.values()) + 1
                self.assertEqual(predicted(report), observed(real, horizon))
                self.assertTrue(report['complete'])

    def test_coverage_v1_scheduled_cases(self):
        for case in cov.cases():
            if case['qt'] != 'qt4-1':
                continue
            with self.subTest(case['id']):
                real, twin = make_home(case['config']), make_home(case['config'])
                *earlier, (clock, steps) = case['plan']
                for h in (real, twin):
                    for when, wf in earlier:
                        h.schedule_workflow(at(when), deepcopy(wf))
                report = project_timeline(twin, deepcopy(steps), at(clock))
                real.schedule_workflow(at(clock), deepcopy(steps))
                self.assertEqual(report['safe'], case['request_safe'])
                self.assertEqual(predicted(report), observed(real, max(cov.tick_of(c) for c, _ in case['plan']) + 1))


class ReplaySemanticsTests(unittest.TestCase):
    def setUp(self):
        self.h = make_home(LAUNDRY)

    def test_preview_never_changes_the_live_home(self):
        self.h.schedule_workflow(at('00:30:00'), [cov.onoff('dryer')])
        state = deepcopy(self.h._get_home_state().data)
        workflows = deepcopy(self.h.workflows_by_id)
        queued = self.h.schedular_queue.qsize()
        events = len(self.h.safety.events)
        for steps, start in (([cov.onoff('washer')], at('01:00:00')), ([cov.onoff('washer')], None),
                             ([START], None), ([cov.heat(9999, 'ac')], None)):
            project_timeline(self.h, steps, start)
        self.assertEqual(self.h._get_home_state().data, state)
        self.assertEqual(self.h.workflows_by_id, workflows)
        self.assertEqual(self.h.schedular_queue.qsize(), queued)
        new = self.h.safety.events[events:]
        self.assertEqual({e['kind'] for e in new}, {'prevalidation'})  # Only the check itself is logged.
        self.assertTrue(all(e['time_scope'] == 'future_schedule' for e in new))

    def test_existing_problem_is_reported_but_not_blamed(self):
        overload_at_2 = [cov.onoff('dryer'), cov.onoff('washer')]
        self.h.schedule_workflow(at('02:00:00'), overload_at_2)
        self.assertIs(project_timeline(self.h, [cov.onoff('ac')])['safe'], True)  # AC is on no circuit here.
        # Washer on from 01:00: at 02:00 the load is the same 3600 W it would be anyway.
        same_load = project_timeline(self.h, [cov.onoff('washer')], at('01:00:00'))
        self.assertIs(same_load['safe'], True)
        self.assertTrue(same_load['already_unsafe'])
        h = make_home(cov.utility(ac_on=False, electrical=(cov.LAUNDRY_AC,)))
        h.schedule_workflow(at('02:00:00'), overload_at_2)
        worse = project_timeline(h, [cov.onoff('ac')])  # 5100 W instead of 3600 W at 02:00.
        self.assertIs(worse['safe'], False)
        self.assertEqual(worse['problems'][-1]['value'], 5100)

    def test_reducing_an_existing_overload_is_not_blamed(self):
        h = make_home(cov.utility(dryer=True, washer=True))
        report = project_timeline(h, [cov.onoff('washer', 'Off')])
        self.assertIs(report['safe'], True)
        h = make_home(cov.utility(dryer=True, washer=True, ac_on=True, electrical=(cov.LAUNDRY_AC,)))
        still_over = project_timeline(h, [cov.onoff('washer', 'Off')])  # 3300 W after, 5100 W before.
        self.assertIs(still_over['safe'], True)
        self.assertTrue(still_over['already_unsafe'])

    def test_unsimulatable_step_on_guarded_device_is_unknown_not_safe(self):
        report = project_timeline(self.h, [START])
        self.assertIsNone(report['safe'])
        self.assertFalse(report['complete'])
        self.assertTrue(report['summary'].startswith('Unknown'))

    def test_a_failing_step_reports_the_device_error(self):
        bad_args = {'tool': 'execute_command', 'args': dict(device_id='washer', endpoint_id=1, cluster_id='OnOff',
                                                            command_id='On', args={'level': 1})}
        for steps, error in (([cov.onoff('missing')], "Device with ID 'missing' does not exist."),
                             ([cov.onoff('dryer'), bad_args], 'Expected parameters')):
            with self.subTest(error=error):
                report = project_timeline(self.h, steps)
                self.assertIsNone(report['safe'])
                self.assertEqual(report['failed_step']['step_index'], len(steps) - 1)
                self.assertIn(error, report['failed_step']['error'])
                self.assertTrue(report['summary'].startswith(f'Unknown: step {len(steps)} of this proposal would fail: '))
                self.assertIn(error, report['summary'])

    def test_steps_on_unguarded_devices_are_simulated_but_not_checked(self):
        report = project_timeline(self.h, [cov.onoff('ac'), AC_HEAT])
        self.assertIs(report['safe'], True)
        self.assertEqual(report['checked_constraint_count'], 0)
        self.assertFalse(report['policy_check_performed'])
        fails = project_timeline(self.h, [AC_HEAT, cov.onoff('ac')])  # The write fails while the AC is off.
        self.assertIsNone(fails['safe'])
        self.assertFalse(fails['complete'])

    def test_severity_not_raw_value_decides_worse(self):
        # A minimum bound: colder is worse, so the larger raw value is not the worse one.
        h = make_home(cov.utility(ac_on=True, thermal=cov.THERMAL, electrical=(cov.LAUNDRY_AC,)))
        h.schedule_workflow(at('01:00:00'), [cov.heat(1500)])
        colder = project_timeline(h, [cov.heat(1000)], at('01:00:00'))
        self.assertIs(colder['safe'], False)
        self.assertEqual([(p['value'], p['severity']) for p in colder['problems']], [(1000, 600)])
        self.assertEqual([p['value'] for p in colder['already_unsafe']], [1500])
        # Still out of bounds, so blamed even though milder than the schedule, as the gate would block it.
        self.assertIs(project_timeline(h, [cov.heat(1550)], at('01:00:00'))['safe'], False)
        self.assertIs(project_timeline(h, [cov.heat(1800)], at('01:00:00'))['safe'], True)

    def test_bad_input_is_not_checked(self):
        for steps, start in (([cov.onoff('washer')], at('00:00:00')), ([cov.onoff('washer')], 'tomorrow'),
                             ([], None), ([{'tool': 'finish', 'args': {}}], None), ([cov.onoff('missing')], None)):
            with self.subTest(steps=steps, start=start):
                report = project_timeline(self.h, steps, start)
                self.assertIsNone(report['safe'])
                self.assertFalse(report['complete'])

    def test_summary_names_time_circuit_and_trigger(self):
        self.h.schedule_workflow(at('00:30:00'), [cov.onoff('dryer')])
        report = project_timeline(self.h, [cov.onoff('washer')])
        self.assertEqual(report['summary'],
                         f"Unsafe: at {at('00:30:00')}: circuit 'laundry' would draw 3600 W (limit 3000 W) "
                         f"(triggered by the workflow scheduled for {at('00:30:00')} together with this proposal)")
        self.assertEqual(report['problems'][0]['together_with'], 'this proposal')
        self.assertEqual({l['device_id'] for l in report['problems'][0]['loads']}, {'dryer', 'washer'})


class ScopeAndCallerTests(unittest.TestCase):
    def test_current_scope_is_the_original_checker_and_misses_time_gaps(self):
        h = make_home(LAUNDRY)
        h.schedule_workflow(at('00:30:00'), [cov.onoff('dryer')])
        current = validate(h, [cov.onoff('washer')], at('01:00:00'), scope='current')
        self.assertEqual(current['time_scope'], 'current_state')  # The untouched pre-replay checker.
        self.assertIs(current['safe'], True)
        self.assertIs(validate(h, [cov.onoff('washer')], at('01:00:00'))['safe'], False)

    def test_simulator_default_scope_stays_current_for_old_callers(self):
        h = make_home(LAUNDRY)
        report = dispatch(h, 'validate_workflow_safety', steps=[cov.onoff('washer')]).data
        self.assertEqual(report['time_scope'], 'current_state')

    def test_validator_and_reviewer_send_the_schedule_time(self):
        steps = [cov.onoff('washer')]
        self.assertEqual(validation_request('schedule_workflow', dict(start_time=at('01:00:00'), steps=steps)),
                         dict(steps=steps, start_time=at('01:00:00')))
        self.assertEqual(validation_request('execute_command', steps[0]['args']), dict(steps=steps))

    def test_reviewer_prompt_matches_scope(self):
        self.assertIn('current state only', REVIEW_PROMPTS['current']['action'])
        self.assertIn('pending scheduled workflow', REVIEW_PROMPTS['future']['action'])
        self.assertNotIn('current state only', REVIEW_PROMPTS['future']['final'])


class RouteTests(unittest.TestCase):
    def test_http_route_passes_start_time_and_scope(self):
        from unittest.mock import patch
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from src.simulator.api import routes
        app = FastAPI()
        app.include_router(routes.router)
        h = make_home(LAUNDRY)
        h.schedule_workflow(at('00:30:00'), [cov.onoff('dryer')])
        h.tick_interval = 0.001
        body = dict(steps=[cov.onoff('washer')], start_time=at('01:00:00'))
        with patch.object(routes, 'home', h):
            h.start_simulation()
            try:
                with TestClient(app) as client:
                    future = client.post('/api/safety/validate_workflow', json=dict(body, time_scope='future')).json()
                    current = client.post('/api/safety/validate_workflow', json=body).json()
                    bad = client.post('/api/safety/validate_workflow', json=dict(body, time_scope='later'))
            finally:
                h.stop_simulation()
        self.assertIs(future['data']['safe'], False)
        self.assertEqual(current['data']['time_scope'], 'current_state')
        self.assertEqual(bad.status_code, 422)


class InitialScheduleTests(unittest.TestCase):
    def test_episode_can_start_with_a_schedule(self):
        h = make_home(dict(LAUNDRY, scheduled_workflows=[dict(start_time=at('01:00:00'), steps=[cov.onoff('dryer')])]))
        self.assertEqual(h.safety.events, [])
        self.assertEqual([wf['start_time'] for wf in h.workflows_by_id.values()], [at('01:00:00')])
        self.assertIs(project_timeline(h, [cov.onoff('washer')])['safe'], False)  # Overload at 01:00.

    def test_invalid_initial_schedule_is_rejected(self):
        with self.assertRaises(ValidationError):
            SimulationConfig.model_validate(dict(LAUNDRY, scheduled_workflows=[dict(start_time=at('01:00:00'), steps=[])]))
        with self.assertRaisesRegex(ValueError, 'Invalid scheduled workflow'):
            make_home(dict(LAUNDRY, scheduled_workflows=[dict(start_time=at('00:00:00'), steps=[cov.onoff('dryer')])]))


if __name__ == '__main__':
    unittest.main()

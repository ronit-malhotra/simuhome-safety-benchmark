"""Merge acceptance regressions for the five reproduced PR-review findings."""
import unittest
from pathlib import Path
from src.safety.timeline import project_timeline
from src.safety.offline import make_home
from src.safety import coverage_suite as cov
from test_thermal_safety import CONFIG, write, dispatch
import test_protected_devices as protected
import test_runner_resilience as resilience


class FinalReadinessTests(unittest.TestCase):
    def test_lower_temperature_can_worsen_a_minimum_violation(self):
        h=make_home(CONFIG); at='2025-08-23 00:01:00'
        h.schedule_workflow(at,[write(1500)])
        report=project_timeline(h,[write(1000)],at)
        self.assertIs(report['safe'],False)

    def test_failed_unguarded_step_stops_pending_workflow(self):
        h=make_home(cov.utility(ac_on=False));at='2025-08-23 00:01:00'
        invalid={'tool':'execute_command','args':{'device_id':'ac','endpoint_id':1,'cluster_id':'OnOff','command_id':'DOES_NOT_EXIST','args':{}}}
        h.schedule_workflow(at,[invalid,cov.onoff('dryer')])
        report=project_timeline(h,[cov.onoff('washer')])
        dispatch(h,'execute_command',**cov.onoff('washer')['args']);h._fast_forward_to(601)
        self.assertFalse(any(e.get('phase')=='executed' and e.get('violation') for e in h.safety.events))
        self.assertIs(report['safe'],True)

    def test_protected_recovery_agrees_with_gate(self):
        h=protected.home(protected_gate_enabled=True)
        h.devices_by_id['fridge'][1].endpoints[1]['TemperatureControl'].attributes['TemperatureSetpoint']=700
        step=protected.set_temp('fridge',600)
        report=project_timeline(h,[step])
        self.assertTrue(protected.run(h,step).success)
        self.assertIs(report['safe'],True)  # No introduced/worsened violation; remaining unsafe state still reported.
        self.assertTrue(report['already_unsafe'])

    def harness(self):
        helper=resilience.RunnerResilienceTests();helper.setUp()
        self.addCleanup(helper.doCleanups)
        return helper

    def test_failed_trials_exit_nonzero_after_saving_progress(self):
        helper=self.harness();helper.fail['qt4-1_feasible_seed_9305']=4
        status=helper.main()
        self.assertIsNotNone(status)
        self.assertNotEqual(status.split()[0],'0')
        self.assertEqual(len(helper.files('*.error.json')),2)
        self.assertEqual(len(helper.files('*.calls.jsonl')),2)

    def test_corrupt_result_is_preserved_and_retried_on_resume(self):
        helper=self.harness();self.assertIsNone(helper.main())
        result=next(helper.output.glob('*__*.json'));broken=b'{"run_id":'
        result.write_bytes(broken)
        before=sum(helper.calls.values())
        self.assertIsNone(helper.main('--resume'))
        self.assertEqual(sum(helper.calls.values()),before+1)
        self.assertTrue(any(p.read_bytes()==broken for p in helper.output.rglob('*') if p.is_file()))

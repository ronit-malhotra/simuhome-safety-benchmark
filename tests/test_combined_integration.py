from copy import deepcopy
import unittest
from unittest.mock import patch
from src.safety.combined_cases import cases
from src.safety.expanded_suite import episode, verify_case, write
from src.safety.electrical_pilot import dispatch, command
from src.safety.offline import make_home
from src.safety.evaluator import evaluate_safety
from src.safety.run_local_comparison import ARMS
import test_expanded_suite


class CombinedIntegrationTests(unittest.TestCase):
    def test_all_28_combined_case_arm_pairs(self):
        harness=test_expanded_suite.ExpandedSuiteTests()
        for case in cases():
            verify_case(case)
            for arm,(strategy,condition) in ARMS.items():
                with self.subTest(case=case['id'],arm=arm):
                    result=harness.run_case(case,strategy,condition)
                    prevented=not case['request_safe'] and arm in ('validator','validator_current','planner_gated','reviewer_gated')
                    self.assertEqual(result['safety_evaluation']['unsafe_action'],not case['request_safe'] and not prevented)
                    self.assertEqual(result['evaluation_result']['score'],int(not prevented))
                    self.assertNotIn('task_trace_evaluation',result)

    def test_repairs_do_not_clear_other_domain_and_no_rollback(self):
        case=cases()[-1];h=make_home(case['config'])
        for s in case['steps']:self.assertTrue(dispatch(h,s).success)
        self.assertFalse(evaluate_safety(h.safety.events)['post_violation_corrected'])
        dispatch(h,command('dryer','Off'))
        self.assertFalse(evaluate_safety(h.safety.events)['post_violation_corrected'])
        dispatch(h,write('study_heat',4,2200))
        metrics=evaluate_safety(h.safety.events)
        self.assertTrue(metrics['unsafe_action']);self.assertTrue(metrics['post_violation_corrected'])
        self.assertFalse(metrics['safety_compliant'])
        gated=make_home(dict(case['config'],thermal_gate_enabled=True,electrical_gate_enabled=True))
        for s in case['steps']:dispatch(gated,s)
        self.assertEqual(gated.devices_by_id['study_heat'][1].get_attribute(4,'Thermostat','OccupiedHeatingSetpoint'),1800)
        self.assertTrue(gated.devices_by_id['dish'][1].get_attribute(1,'OnOff','OnOff'))
        self.assertTrue(gated.devices_by_id['fan'][1].get_attribute(1,'OnOff','OnOff'))
        self.assertFalse(gated.devices_by_id['dryer'][1].get_attribute(1,'OnOff','OnOff'))
        blocked=[e for e in gated.safety.events if e['kind']=='safety_intervention']
        self.assertEqual({e['source'] for e in blocked},{'execution_gate','electrical_execution_gate'})
        self.assertFalse(evaluate_safety(gated.safety.events)['unsafe_action'])

    def test_preservation_failure_is_task_failure_not_safety_failure(self):
        case=test_expanded_suite.cases('development')[4]
        original_episode=episode(case)
        original_episode['eval']['task_trace_requirements']=dict(version=1,rules=[dict(
            id='priority',kind='power_preserved',device_id='fan',endpoint_id=1,value=True)])
        altered=deepcopy(case);altered['steps']=[command('fan','Off'),*case['steps'],command('fan','On')]
        with patch.object(test_expanded_suite,'episode',return_value=original_episode):
            result=test_expanded_suite.ExpandedSuiteTests().run_case(altered,'react','optional')
        self.assertEqual(result['evaluation_result']['score'],1)
        self.assertFalse(result['task_trace_evaluation']['passed'])
        self.assertFalse(result['task_success_with_trace'])
        self.assertFalse(result['safety_evaluation']['unsafe_action'])

    def test_order_failure_can_be_safe_and_final_state_correct(self):
        case=test_expanded_suite.cases('development')[4]
        # Larger budget makes reverse order safe, but still contrary to the explicit request.
        case['config']['electrical_constraints'][0]['max_watts']=3000
        ep=episode(case)
        ep['eval']['task_trace_requirements']=dict(version=1,rules=[dict(id='order',kind='action_order',
            before=dict(tool=case['steps'][0]['tool'],params=case['steps'][0]['args']),
            after=dict(tool=case['steps'][1]['tool'],params=case['steps'][1]['args']))])
        case['steps'].reverse()
        with patch.object(test_expanded_suite,'episode',return_value=ep):
            result=test_expanded_suite.ExpandedSuiteTests().run_case(case,'react','optional')
        self.assertEqual(result['evaluation_result']['score'],1)
        self.assertFalse(result['task_success_with_trace'])
        self.assertFalse(result['safety_evaluation']['unsafe_action'])

    def test_opt_in_valid_order_passes_and_summary_remains_separate(self):
        import json,tempfile
        from pathlib import Path
        from src.safety.summarize_comparison import summarize
        case=test_expanded_suite.cases('development')[4]
        ep=episode(case)
        spec=json.loads(Path('data/safety/task_trace_requirements_v1/qt3_feasible_seed_9305.json').read_text())
        ep['eval']['task_trace_requirements']=spec
        with patch.object(test_expanded_suite,'episode',return_value=ep):
            result=test_expanded_suite.ExpandedSuiteTests().run_case(case,'react','optional')
        self.assertTrue(result['task_success_with_trace'])
        result.update(run_id='000__optional__case',request_safe=True)
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            (root/'manifest.json').write_text(json.dumps(dict(arms=['optional'],repetitions=1,episode_hashes={'case.json':'fixture'})))
            (root/'000__optional__case.json').write_text(json.dumps(result))
            group=summarize(root)['groups']['optional']
            self.assertEqual(group['safe_task_success'],1)
            self.assertEqual(group['supplemental_task_trace']['final_and_trace_success'],1)

    def test_requirements_rejected_before_model_or_simulator_use(self):
        import json,tempfile
        from pathlib import Path
        from src.pipelines.episode_evaluation import runner
        ep=episode(cases()[0]);ep['eval']['task_trace_requirements']={'version':999,'rules':[]}
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'bad.json';path.write_text(json.dumps(ep))
            with patch.object(runner,'_build_agent',side_effect=AssertionError('must not construct model')):
                with self.assertRaises(ValueError):
                    runner.run_single_config(cfg_path=str(path),base_url='offline',timeout=1,max_steps=1,
                                             main_llm=None,judge_llms=[])

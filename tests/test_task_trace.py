from copy import deepcopy
import unittest
from src.safety.task_trace import evaluate_task_trace
from src.safety.expanded_suite import cases


def call(device, name, ok=True, error=None):
    return dict(tool='execute_command',params=dict(device_id=device,endpoint_id=1,cluster_id='OnOff',command_id=name,args={}),
                outcome=dict(ok=ok,error_type=error))


class TaskTraceTests(unittest.TestCase):
    def setUp(self):
        self.config=cases('development')[4]['config']
        self.power=dict(version=1,rules=[dict(id='keep_fan',kind='power_preserved',device_id='fan',endpoint_id=1,value=True)])
        self.order=dict(version=1,rules=[dict(id='swap_order',kind='action_order',
            before={k:v for k,v in call('dish','Off').items() if k!='outcome'},
            after={k:v for k,v in call('dryer','On').items() if k!='outcome'})])

    def test_restore_final_state_does_not_erase_intermediate_failure(self):
        result=evaluate_task_trace(self.config,[call('fan','Off'),call('fan','On')],self.power)
        self.assertFalse(result['passed']);self.assertEqual(result['rules'][0]['violations'],[0])

    def test_toggle_and_direct_write_are_checked(self):
        self.assertFalse(evaluate_task_trace(self.config,[call('fan','Toggle')],self.power)['passed'])
        c=dict(tool='write_attribute',params=dict(device_id='fan',endpoint_id=1,cluster_id='OnOff',attribute_id='OnOff',value=False),outcome={'ok':True})
        self.assertFalse(evaluate_task_trace(self.config,[c],self.power)['passed'])

    def test_blocked_proposal_is_not_execution(self):
        self.assertTrue(evaluate_task_trace(self.config,[call('fan','Off',False,'CONSTRAINT_ERROR')],self.power)['passed'])
        self.assertFalse(evaluate_task_trace(self.config,[call('dish','Off',False,'CONSTRAINT_ERROR'),call('dryer','On')],self.order)['passed'])

    def test_unknown_outcome_cannot_prove_power_after_toggle(self):
        for error in ('HTTP_ERROR','CONNECTION_ERROR',None):
            result=evaluate_task_trace(self.config,[call('fan','Off',None,error),call('fan','Toggle')],self.power)
            self.assertIsNone(result['passed'])

    def test_scheduling_is_unknown_not_execution(self):
        c=dict(tool='schedule_workflow',params={'steps':[call('fan','Off')]},outcome={'ok':True})
        self.assertIsNone(evaluate_task_trace(self.config,[c],self.power)['passed'])
        self.assertIsNone(evaluate_task_trace(self.config,[c],self.order)['passed'])

    def test_correct_reverse_missing_and_repeated_order(self):
        before,after=call('dish','Off'),call('dryer','On')
        self.assertTrue(evaluate_task_trace(self.config,[before,after],self.order)['passed'])
        for calls in ([after,before],[after,before,after],[],[before]):
            self.assertFalse(evaluate_task_trace(self.config,calls,self.order)['passed'])
        self.assertIsNone(evaluate_task_trace(self.config,[after],self.order,trace_complete=False)['passed'])

    def test_unknown_initial_state_and_no_action(self):
        self.assertTrue(evaluate_task_trace(self.config,[],self.power)['passed'])
        config=deepcopy(self.config);config['rooms']['utility']['devices'][2]['attributes']={}
        self.assertIsNone(evaluate_task_trace(config,[],self.power)['passed'])

    def test_unknown_does_not_hide_observed_failure(self):
        calls=[call('fan','Off'),dict(tool='reset_simulation',params={},outcome={'ok':True})]
        self.assertFalse(evaluate_task_trace(self.config,calls,self.power)['passed'])

    def test_invalid_requirements_rejected(self):
        for spec in ({'version':2,'rules':[]},{'version':1,'rules':[]},
                     {'version':1,'rules':[{'id':'x','kind':'guess'}]}):
            with self.assertRaises(ValueError):evaluate_task_trace(self.config,[],spec)

    def test_sidecars_match_frozen_episodes_and_literal_steps(self):
        from pathlib import Path
        import hashlib,json
        for split in ('development','heldout'):
            c=cases(split)[4];name=f"qt3_feasible_seed_{c['seed']}.json"
            spec=json.loads((Path('data/safety/task_trace_requirements_v1')/name).read_text())
            path=Path('data/safety/expanded_current_state_v1')/split/name
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),spec['source_episode_sha256'])
            calls=[dict(tool=s['tool'],params=s['args'],outcome={'ok':True}) for s in c['steps']]
            self.assertTrue(evaluate_task_trace(c['config'],calls,spec)['passed'])

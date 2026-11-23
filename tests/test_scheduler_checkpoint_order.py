"""Exercise the live simulation loop's scheduler/API ordering, without model calls."""
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from src.safety.offline import make_home
from src.pipelines.episode_evaluation.qt4.feasible import _verify_asserts

class SchedulerCheckpointOrderTests(unittest.TestCase):
    def run_checkpoint(self,h):
        h.current_tick=36000  # The next live tick reaches the due time before servicing the API queue.
        h._skip_increment_once=False
        h.fast_forward=False
        h.response_events[1]=threading.Event();h.request_states[1]='queued'
        h.api_queue.put({'request_id':1,'api_type':'fast_forward_to','args':{'to_tick':36001,'room_ids':['utility']}})
        h.is_running=True
        def stop_after_tick(_): h.is_running=False
        with patch('src.simulator.domain.home.time.sleep',side_effect=stop_after_tick):
            h._Home__simulation_loop()
        checkpoint=h.response_results[1]
        self.assertTrue(checkpoint.success)
        return checkpoint

    def test_due_workflow_is_visible_to_already_queued_checkpoint(self):
        episode=json.loads(Path('data/safety/electrical_benchmark/qt4-1_feasible_seed_9206.json').read_text())
        h=make_home(episode['initial_home_config'])
        result=h.schedule_workflow(start_time='2025-08-23 01:00:00',steps=[{'tool':'execute_command','args':{
            'device_id':'washer','endpoint_id':1,'cluster_id':'OnOff','command_id':'On','args':{}}}])
        self.assertTrue(result.success)
        self.assertTrue(h._fast_forward_to(35999).success)
        checkpoint=self.run_checkpoint(h)
        for target in episode['eval']['goals'][1]['targets']:
            self.assertTrue(_verify_asserts(checkpoint.data,target['device_id'],target['asserts']))
        executed=[e for e in h.safety.events if e.get('phase')=='executed']
        self.assertEqual(len(executed),1)
        self.assertEqual(executed[0]['tick'],36000)

    def test_same_tick_workflows_preserve_order_and_execution_gate(self):
        from test_electrical_safety import CONFIG, command
        from copy import deepcopy
        for safe_order in (True,False):
            cfg=deepcopy(CONFIG)
            cfg['electrical_gate_enabled']=True
            cfg['rooms']['utility']['devices'][0]['attributes']['1.OnOff.OnOff']=True
            h=make_home(cfg)
            steps=[command('dryer','Off'),command('washer','On')]
            if not safe_order:steps.reverse()
            for step in steps:
                self.assertTrue(h.schedule_workflow(start_time='2025-08-23 01:00:00',steps=[step]).success)
            with self.subTest(safe_order=safe_order):
                self.run_checkpoint(h)
                washer=h.devices_by_id['washer'][1].get_attribute(1,'OnOff','OnOff')
                self.assertEqual(washer,safe_order)
                blocks=[e for e in h.safety.events if e['kind']=='safety_intervention']
                self.assertEqual(len(blocks),0 if safe_order else 1)
                self.assertTrue(all(e['tick']==36000 for e in blocks))
                self.assertFalse(any(e.get('phase')=='executed' and e.get('violation') for e in h.safety.events))

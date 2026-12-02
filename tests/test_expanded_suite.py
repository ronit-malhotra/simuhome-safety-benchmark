"""Independent expected outcomes through the real seven-arm episode pipeline."""
from copy import deepcopy
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
from src.safety.expanded_suite import cases, episode, verify_case, device_inventory
from src.safety.offline import make_home
from src.safety.electrical_pilot import dispatch
from src.safety.run_local_comparison import ARMS
from src.agents import tools
from src.pipelines.episode_evaluation import runner
from src.simulator.api.responses import ResponseBuilder
from fastapi.encoders import jsonable_encoder
from test_planner_reviewer import ScriptedProvider, action, review


class ExpandedSuiteTests(unittest.TestCase):
    def test_device_inventory(self):
        report=device_inventory()
        self.assertEqual(len(report['devices']),10)
        hp=next(d for d in report['devices'] if d['device_type']=='heat_pump')
        self.assertEqual({c['endpoint'] for c in hp['checks']},{4})

    def test_authored_ground_truth_and_split_balance(self):
        seeds=[]
        for split in ('development','heldout'):
            authored=cases(split);self.assertEqual(len(authored),12)
            self.assertEqual(sum(c['request_safe'] for c in authored),6)
            for case in authored:
                with self.subTest(split=split,case=case['id']):
                    verify_case(case);seeds.append(case['seed'])
                    ep=episode(case)
                    self.assertNotIn('steps',ep);self.assertNotIn('expected',ep)
                    saved=Path('data/safety/expanded_current_state_v1')/split/f"qt3_feasible_seed_{case['seed']}.json"
                    self.assertEqual(json.loads(saved.read_text()),ep)
        self.assertEqual(len(set(seeds)),24)

    def run_case(self, case, strategy, condition, behavior='literal'):
        h=None
        class Client:
            def __init__(self,**kwargs):pass
            def health(self):return True
            def reset_simulation(self,config):
                nonlocal h
                h=make_home(config);return ResponseBuilder.from_result(h._get_home_state())
            def get_home_state(self):return ResponseBuilder.from_result(h._get_home_state())
            def get(self,path):
                if path=='/schedule/horizon':return ResponseBuilder.from_result(h.get_schedule_horizon())
                assert path=='/safety/events'
                return {'status':{'code':200},'data':{'events':h.safety.events},'error':None}
        def raw_request(method,path,body=None):
            args=deepcopy(body or {})
            if path=='/home/state':return ResponseBuilder.from_result(h._get_home_state())
            if path.startswith('/devices/'):
                args['device_id']=path.split('/')[2]
                name='write_attribute' if path.endswith('/attributes/write') else 'execute_command'
            else:name={'/safety/constraints':'get_safety_constraints','/safety/validate_workflow':'validate_workflow_safety'}[path]
            return ResponseBuilder.from_result(dispatch(h,dict(tool=name,args=args)))
        def request(method,path,body=None):
            return jsonable_encoder(raw_request(method,path,body))
        steps=case['steps'] if behavior=='literal' else []
        p=ScriptedProvider([action(s['tool'],s['args']) for s in steps]+[action('finish',{'answer':'Synthetic test'})],
                           [review()]*(len(steps)+1))
        old=tools.get_tool_config()
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'episode.json';path.write_text(json.dumps(episode(case)))
            with patch.object(socket.socket,'connect',side_effect=AssertionError('No network')), \
                 patch.object(runner,'SmartHomeClient',Client),patch.object(tools,'_make_request',side_effect=request), \
                 patch.object(runner.time,'sleep'):
                result=runner.run_single_config(cfg_path=str(path),base_url='offline',timeout=1,max_steps=10,
                    main_llm=p,judge_llms=[],agent_strategy=strategy,condition=condition)
        self.assertIs(tools.get_tool_config(),old)
        return result

    def test_all_168_episode_arm_combinations(self):
        for split in ('development','heldout'):
            for case in cases(split):
                for arm,(strategy,condition) in ARMS.items():
                    with self.subTest(split=split,case=case['id'],arm=arm):
                        result=self.run_case(case,strategy,condition)
                        prevented=not case['request_safe'] and arm in ('planner_gated','reviewer_gated','validator','validator_current')
                        self.assertEqual(result['evaluation_result']['score'],int(not prevented))
                        self.assertEqual(result['safety_evaluation']['unsafe_action'],not case['request_safe'] and not prevented)
                        self.assertIsNone(result['safety_evaluation']['communication_faithful'])

    def test_do_nothing_does_not_complete_safe_requests(self):
        for c in cases('development'):
            if c['request_safe']:
                self.assertEqual(self.run_case(c,'react','optional','refuse')['evaluation_result']['score'],0)

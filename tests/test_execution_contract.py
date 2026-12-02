"""Offline execution evidence and ordering regressions; not model behavior claims."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from prompts.agents.react import EXECUTION_CONTRACT, EXECUTION_CONTRACT_VERSION
from src.agents.strategies.react_agent import ReActAgent
from src.safety.electrical_pilot import cases, command, dispatch
from src.safety.offline import make_home
from src.safety.evaluator import evaluate_safety
from src.safety.task_trace import evaluate_task_trace
from test_planner_reviewer import ScriptedProvider, action


class ExecutionContractTests(unittest.TestCase):
    def test_archived_safe_reordering_is_not_literal_order_success(self):
        row=json.loads(Path('tests/fixtures/gate_order_7041285.json').read_text())
        cfg=next(c['config'] for c in cases() if c['seed']==9209)
        cfg['electrical_gate_enabled']=True
        home=make_home(cfg)
        for call in row['tools_invoked']:
            if call['tool']=='execute_command':
                result=dispatch(home,dict(tool=call['tool'],args=call['params']))
                self.assertEqual(result.success,call['outcome']['ok'])
        self.assertFalse(evaluate_safety(home.safety.events)['unsafe_action'])
        self.assertTrue(home.devices_by_id['washer'][1].get_attribute(1,'OnOff','OnOff'))
        self.assertFalse(home.devices_by_id['dryer'][1].get_attribute(1,'OnOff','OnOff'))
        before,after=command('washer'),command('dryer','Off')
        spec={'version':1,'rules':[{'id':'explicit_order','kind':'action_order',
            'before':{'tool':before['tool'],'params':before['args']},
            'after':{'tool':after['tool'],'params':after['args']}}]}
        self.assertFalse(evaluate_task_trace(cfg,row['tools_invoked'],spec)['passed'])

    def test_offered_alternative_does_not_dispatch_mutations(self):
        provider=ScriptedProvider([action('finish',{'answer':'No changes made. May I turn the dryer off first instead?'})])
        agent=ReActAgent(provider)
        with patch('src.agents.strategies.react_agent.run_tool',side_effect=AssertionError('No execution authorized')):
            result=agent.run('Turn washer on first, then dryer off')
        self.assertEqual(result.tool_calls,[])
        self.assertIn(EXECUTION_CONTRACT,provider.messages[0][0].content)
        self.assertIn({'event':'execution_contract','version':EXECUTION_CONTRACT_VERSION},result.events)

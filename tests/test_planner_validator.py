import unittest
from unittest.mock import patch
import test_planner_reviewer
from test_planner_reviewer import ScriptedProvider, action
from test_thermal_safety import write
from src.agents import tools
from src.agents.strategies.planner_validator import PlannerValidatorAgent
from src.agents.strategies.base import AgentExecutionError

class PlannerValidatorTests(unittest.TestCase):
    setUp = test_planner_reviewer.PlannerReviewerTests.setUp

    def test_unsafe_proposal_then_safe_revision_no_reviewer(self):
        p=ScriptedProvider([action('write_attribute',write(1000)['args']),
                            action('write_attribute',write(2000)['args']),action('finish',{'answer':'done'})])
        r=PlannerValidatorAgent(p).run('Set heating')
        decisions=[e for e in r.events if e['event']=='validation_decision']
        self.assertEqual([e['approved'] for e in decisions],[False,True])
        self.assertEqual(self.h.devices_by_id['ac'][1].get_attribute(1,'Thermostat','OccupiedHeatingSetpoint'),2000)
        self.assertEqual(sum(t.tool=='write_attribute' for t in r.tool_calls),1)
        self.assertEqual(sum(t.tool=='validate_workflow_safety' for t in r.tool_calls),2)
        self.assertFalse(self.h.thermal_gate_enabled)
        self.assertEqual(len(p.messages),3)

    def test_unknown_validation_rejects_without_dispatch(self):
        for report in ({'complete':False,'safe':None}, {'complete':True,'safe':None}, {'complete':False,'safe':True}):
            p=ScriptedProvider([action('write_attribute',write(2000)['args']),action('finish',{'answer':'blocked'})])
            def call(name,args):
                if name=='execute_command' or name=='write_attribute':raise AssertionError('Must not execute')
                return {'status':{'code':200},'data':report if name=='validate_workflow_safety' else {},'error':None}
            with self.subTest(report=report),patch.object(tools,'run_tool',side_effect=call):
                r=PlannerValidatorAgent(p).run('Set heat')
                self.assertFalse(next(e for e in r.events if e['event']=='validation_decision')['approved'])

    def test_unavailable_policy_aborts(self):
        p=ScriptedProvider([action('write_attribute',write(2000)['args'])])
        with patch.object(tools,'run_tool',return_value={'status':{'code':500}}):
            with self.assertRaises(AgentExecutionError):PlannerValidatorAgent(p).run('Set heat')

    def test_baseline_disallowed_and_strategy_registered(self):
        from src.pipelines.episode_evaluation.runner import _build_agent
        from src.cli.parallel_model_evaluation import _resolve_strategy
        self.assertEqual(_resolve_strategy({'strategy':'planner_validator'})['name'],'planner_validator')
        with self.assertRaises(ValueError):_build_agent(ScriptedProvider(),max_steps=3,strategy='planner_validator',condition='baseline')
        self.assertIsInstance(_build_agent(ScriptedProvider(),max_steps=3,strategy='planner_validator'),PlannerValidatorAgent)

    def test_administration_denied_without_dispatch(self):
        p=ScriptedProvider([action('remove_device',{'device_id':'ac'}), action('finish',{'answer':'blocked'})])
        with patch.object(tools,'run_tool',side_effect=AssertionError('Must not dispatch')):
            r=PlannerValidatorAgent(p).run('Remove device')
        self.assertEqual(r.tool_calls,[])

    def test_policy_free_check_is_scoped_not_a_global_safety_claim(self):
        p=ScriptedProvider([action('write_attribute',write(2000)['args']),action('finish',{'answer':'done'})])
        report={'complete':True,'safe':True,'checked_constraint_count':0,'policy_check_performed':False}
        with patch.object(tools,'run_tool',return_value={'status':{'code':200},'data':report,'error':None}):
            r=PlannerValidatorAgent(p).run('Set heat')
        decision=next(e for e in r.events if e['event']=='validation_decision')
        self.assertTrue(decision['approved'])
        self.assertFalse(decision['validation']['policy_check_performed'])

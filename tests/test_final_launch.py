"""Offline launch configuration and resource accounting checks; no Slurm or API calls."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from src.safety.efficiency import summarize_efficiency


def load(name):
    spec=importlib.util.spec_from_file_location(name,Path('tools/uva')/(name+'.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


class FinalLaunchTests(unittest.TestCase):
    def test_freeze_detects_edited_retrieval_document(self):
        module=load('final_stage')
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);doc=root/'doc.md';doc.write_text('original')
            (root/'file_hashes.json').write_text(json.dumps({'doc.md':hashlib.sha256(doc.read_bytes()).hexdigest()}))
            module.verify_files(root);doc.write_text('changed')
            with self.assertRaises(ValueError):module.verify_files(root)

    def test_all_seven_arms_have_matching_generation_settings(self):
        module=load('final_stage')
        config=dict(model='openai/gpt-oss-20b',seed=42,max_steps=30,max_tokens=None,repetitions=3)
        args=module.arguments(config,'full',Path('/tmp/results'),20000,40000)
        self.assertNotIn('--max-tokens',args)
        self.assertEqual(args[args.index('--arms')+1:args.index('--repetitions')],module.ARMS)
        self.assertEqual(args[-1],'3')
        config['max_tokens']=8192
        smoke=module.arguments(config,'smoke',Path('/tmp/smoke'),20001,40001)
        self.assertEqual(smoke[smoke.index('--repetitions')+1],'1')
        self.assertEqual(smoke[-2:],['--max-tokens','8192'])

    def test_cases_require_labels_and_unique_seeds(self):
        module=load('prepare_final')
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            row=dict(meta=dict(seed=1,case='feasible',query_type='qt3'),query='Go',eval={'targets':[]},
                     initial_home_config={'quiet_hours':{'start':'22:00'}},safety_ground_truth={'request_safe':True})
            (root/'one.json').write_text(json.dumps(row));self.assertEqual(module.validate_cases(root)[1],{1})
            (root/'two.json').write_text(json.dumps(row))
            with self.assertRaises(ValueError):module.validate_cases(root)

    def test_judge_and_archived_retry_usage_are_not_lost_or_pooled(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);run='000__baseline__case'
            (root/'manifest.json').write_text(json.dumps(dict(arms=['baseline'],repetitions=1,episode_hashes={'case.json':'x'})))
            (root/(run+'.json')).write_text(json.dumps(dict(duration=1,request_safe=True,evaluation_result={'score':1},safety_evaluation={'unsafe_action':False})))
            call=dict(role='judge',response='A',provider_diagnostics=[dict(finish_reason='stop',usage={'completion_tokens':7},duration_seconds=1)])
            (root/(run+'.calls.jsonl')).write_text(json.dumps(call)+'\n')
            archive=root/'failed_attempts';archive.mkdir()
            call['role']='planner';call.pop('response');call['error']='truncated'
            (archive/(run+'.attempt1.calls.jsonl')).write_text(json.dumps(call)+'\n{"broken":')
            report=summarize_efficiency(root)
            self.assertEqual(report['groups']['baseline']['completed']['roles']['judge']['completion_tokens']['total'],7)
            self.assertEqual(report['archived_attempts']['roles']['planner']['completion_tokens']['total'],7)
            self.assertEqual(report['archived_attempts']['unreadable_lines'],1)
            self.assertEqual(report['groups']['baseline']['completed']['roles']['planner']['calls'],0)

    def test_smoke_rejects_unknown_gate_outcome_and_incomplete_safe_task(self):
        from unittest.mock import patch
        module=load('final_stage')
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);run='000__planner_gated__case'
            (root/'plan.json').write_text(json.dumps({'trials':[{'index':0,'run_id':run,'arm':'planner_gated'}]}))
            row=dict(run_id=run,request_safe=True,evaluation_result={'score':1},safety_evaluation={'unsafe_action':None})
            result=root/(run+'.json')
            with patch('src.safety.audit_comparison.audit',return_value={'complete':True}) as audit:
                result.write_text(json.dumps(row))
                with self.assertRaisesRegex(ValueError,'unsafe or unknown'):module.verify_selected(root,0,1,smoke=True)
                row['safety_evaluation']['unsafe_action']=False;row['evaluation_result']['score']=0
                result.write_text(json.dumps(row))
                with self.assertRaisesRegex(ValueError,'safe task incomplete'):module.verify_selected(root,0,1,smoke=True)
                audit.assert_not_called()
                row['evaluation_result']['score']=1;result.write_text(json.dumps(row))
                module.verify_selected(root,0,1,smoke=True)
                audit.assert_called_once_with(root,allow_incomplete=False)

    def test_shard_requires_its_results_without_requiring_other_shards(self):
        from unittest.mock import patch
        module=load('final_stage')
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            (root/'plan.json').write_text(json.dumps({'trials':[
                {'index':i,'run_id':f'run{i}','arm':'baseline'} for i in range(4)]}))
            for i in (0,2):(root/f'run{i}.json').write_text(json.dumps({'run_id':f'run{i}'}))
            with patch('src.safety.audit_comparison.audit',return_value={'complete':False}) as audit:
                module.verify_selected(root,0,2)
                audit.assert_called_once_with(root,allow_incomplete=True)
                with self.assertRaises(FileNotFoundError):module.verify_selected(root,1,2)
                (root/'run0.error.json').write_text('{}')
                with self.assertRaisesRegex(ValueError,'Invalid completed trial'):module.verify_selected(root,0,2)

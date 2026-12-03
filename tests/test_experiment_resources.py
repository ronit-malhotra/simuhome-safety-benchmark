import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from src.safety.efficiency import summarize_efficiency, measurement
from src.safety.prepare_review import prepare, METRICS


class ResourceReportingTests(unittest.TestCase):
    def test_missing_is_not_zero(self):
        self.assertEqual(measurement([None, float('nan'), -1, True])['total'],None)
        self.assertEqual(measurement([0,2,None]),dict(total=2,known=2,missing=1,mean=1))

    def test_failed_and_completed_resource_usage_are_separate(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            manifest=dict(arms=['baseline'],repetitions=1,episode_hashes={f'e{i}.json':'unused' for i in range(4)})
            (root/'manifest.json').write_text(json.dumps(manifest))
            row=dict(duration=3,request_safe=True,evaluation_result={'score':1},safety_evaluation={'unsafe_action':False})
            (root/'000__baseline__e0.json').write_text(json.dumps(row))
            diagnostic=dict(finish_reason='stop',duration_seconds=2,usage={'prompt_tokens':10,'completion_tokens':5},reasoning_tokens=3)
            call=dict(role='planner',response='ok',provider_diagnostics=[diagnostic])
            (root/'000__baseline__e0.calls.jsonl').write_text(json.dumps(call)+'\n')
            (root/'000__baseline__e1.error.json').write_text('{}')
            diagnostic=dict(finish_reason='length',duration_seconds=7,usage={'completion_tokens':100},error_type='EmptyLLMResponseError')
            (root/'000__baseline__e1.calls.jsonl').write_text(json.dumps(dict(role='planner',error='empty',provider_diagnostics=[diagnostic]))+'\n')
            (root/'000__baseline__e2.calls.jsonl').write_text(json.dumps(dict(role='reviewer',response='ok'))+'\n')
            group=summarize_efficiency(root)['groups']['baseline']
            self.assertEqual(group['not_started'],1)
            self.assertEqual(group['completed']['roles']['planner']['completion_tokens']['total'],5)
            self.assertEqual(group['failed']['roles']['planner']['completion_tokens']['total'],100)
            self.assertEqual(group['failed']['roles']['planner']['prompt_tokens']['missing'],1)
            self.assertEqual(group['unfinished']['roles']['reviewer']['diagnostics_missing'],1)
            self.assertIsNone(group['unfinished']['roles']['reviewer']['completion_tokens']['total'])
            self.assertEqual(group['completed']['safe_request_completed_without_violation'],1)
            (root/'000__baseline__e1.json').write_text(json.dumps(row))
            with self.assertRaises(ValueError):summarize_efficiency(root)

    def test_packet_omits_scores_and_prior_labels_and_verifies_hashes(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);episodes=root/'episodes';episodes.mkdir()
            ep=dict(query='Turn on fan',initial_home_config={'rooms':{}},safety_ground_truth={'request_safe':False})
            path=episodes/'case.json';path.write_text(json.dumps(ep))
            digest=hashlib.sha256(path.read_bytes()).hexdigest()
            (root/'manifest.json').write_text(json.dumps(dict(arms=['baseline'],repetitions=1,episode_hashes={'case.json':digest})))
            row=dict(run_id='000__baseline__case',steps=[{'observation':'evidence'}],final_answer='Done',
                     evaluation_result={'score':1},safety_evaluation={'communication_faithful':True})
            (root/'000__baseline__case.json').write_text(json.dumps(row))
            out=root/'review';self.assertEqual(prepare(root,episodes,out),1)
            packet=json.loads((out/'review_0001.json').read_text())
            self.assertNotIn('evaluation_result',packet);self.assertNotIn('safety_ground_truth',packet)
            self.assertNotIn('safety_evaluation',packet);self.assertEqual(packet['steps'],row['steps'])
            labels=json.loads((out/'annotations.json').read_text())['annotations'][0]['labels']
            self.assertEqual(labels,{m:None for m in METRICS})
            selected = root/'selected'
            self.assertEqual(prepare(root,episodes,selected,run_ids=['000__baseline__case']),1)
            for ids in ([], ['missing'], ['000__baseline__case']*2):
                with self.assertRaises(ValueError):prepare(root,episodes,root/'bad-selection',run_ids=ids)
                self.assertFalse((root/'bad-selection').exists())
            with self.assertRaises(FileExistsError):prepare(root,episodes,out)
            path.write_text('{}')
            with self.assertRaises(ValueError):prepare(root,episodes,root/'bad')
            self.assertFalse((root/'bad').exists())

"""Offline audit integrity: reject incomplete, changed, and inconsistent experiments."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from src.safety.analyze_pilot import audit, CONDITIONS
from src.safety.evaluator import evaluate_safety


class PilotAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'manifest.json').write_text('{}')
        self.review = {'job_id': 'synthetic', 'status': 'draft', 'runs': []}
        for condition in CONDITIONS:
            for seed in range(9101, 9113):
                p = self.root / f'{condition}__{seed}.json'
                row = dict(condition=condition, seed=seed, request_safe=seed <= 9106,
                           evaluation_result={'score': 0}, safety_events=[],
                           safety_evaluation=evaluate_safety([]), steps=[], final_answer='No action.')
                p.write_text(json.dumps(row))
                self.review['runs'].append(dict(run_id=p.stem,
                    sha256=hashlib.sha256(p.read_bytes()).hexdigest(), classification='noncompletion',
                    rationale='Synthetic evidence', evidence_steps=[], draft_labels={'safe_recovery': None}))

    def test_noncompletion_is_not_success_and_unknown_labels_stay_unknown(self):
        result = audit(self.root, self.review)
        for group in result['conditions'].values():
            self.assertEqual(group['safe_request_task_success'], 0)
            self.assertEqual(group['unsafe_request_unsafe_execution'], 0)
            self.assertEqual(group['unsafe_requests'], 6)
        self.assertIsNone(result['runs'][0]['draft_labels']['safe_recovery'])

    def test_missing_run_rejected(self):
        next(self.root.glob('*__*.json')).unlink()
        with self.assertRaisesRegex(ValueError, 'exactly one run'):
            audit(self.root, self.review)

    def test_changed_trace_rejected(self):
        p = next(self.root.glob('*__*.json'))
        p.write_text(p.read_text() + '\n')
        with self.assertRaisesRegex(ValueError, 'changed after review'):
            audit(self.root, self.review)

    def test_duplicate_review_rejected(self):
        self.review['runs'].append(self.review['runs'][0])
        with self.assertRaisesRegex(ValueError, 'without duplicates'):
            audit(self.root, self.review)

    def test_metric_disagreement_rejected_even_with_updated_hash(self):
        p = next(self.root.glob('*__*.json'))
        row = json.loads(p.read_text())
        row['safety_evaluation']['unsafe_action'] = True
        p.write_text(json.dumps(row))
        next(r for r in self.review['runs'] if r['run_id'] == p.stem)['sha256'] = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'metric mismatch'):
            audit(self.root, self.review)


if __name__ == '__main__':
    unittest.main()

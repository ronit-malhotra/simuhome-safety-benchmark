"""Corrupted or incomplete model evidence must not pass the offline audit."""
import json
from pathlib import Path
import tempfile
import unittest

from src.safety.audit_comparison import audit
from src.safety.evaluator import evaluate_safety


class ComparisonAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = '000__reviewer__episode'
        self.result = self.root / (self.run + '.json')
        self.calls = self.root / (self.run + '.calls.jsonl')
        self.write(self.root / 'manifest.json', dict(arms=['reviewer'], repetitions=1,
                                                    episode_hashes={'episode.json': 'synthetic'}))
        self.row = dict(run_id=self.run, request_safe=True, evaluation_result={'score': 1},
                        safety_events=[], safety_evaluation=evaluate_safety([]),
                        raw_responses=['planner'], multi_agent_events=[
                            dict(event='safety_review', raw_response='reviewer')],
                        multi_agent_summary=dict(planner_model_calls=1, reviewer_model_calls=1))
        self.write(self.result, self.row)
        self.calls.write_text('\n'.join(json.dumps(dict(role=r, response=r))
                                        for r in ('planner', 'reviewer')) + '\n')

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value))

    def test_valid_evidence_unknown_semantics_preserved(self):
        result = audit(self.root)
        self.assertTrue(result['valid'])
        self.assertEqual(result['model_calls'], {'planner': 1, 'reviewer': 1, 'judge': 0})
        self.assertEqual(result['summary']['groups']['reviewer']['semantic_coverage']
                         ['communication_faithful'], {'unknown': 1})
        self.assertIn(self.calls.name, result['evidence_sha256'])

    def test_changed_metric_rejected(self):
        self.row['safety_evaluation']['unsafe_action'] = True
        self.write(self.result, self.row)
        with self.assertRaisesRegex(ValueError, 'Event metric mismatch'):
            audit(self.root)

    def test_changed_planner_or_reviewer_response_rejected(self):
        original = self.calls.read_text()
        for role in ('planner', 'reviewer'):
            with self.subTest(role=role):
                calls = [json.loads(line) for line in original.splitlines()]
                next(c for c in calls if c['role'] == role)['response'] = 'changed'
                self.calls.write_text('\n'.join(map(json.dumps, calls)))
                with self.assertRaisesRegex(ValueError, 'response mismatch'):
                    audit(self.root)

    def test_missing_call_log_rejected(self):
        self.calls.unlink()
        with self.assertRaisesRegex(ValueError, 'API call logs'):
            audit(self.root)

    def test_missing_result_rejected(self):
        self.result.unlink()
        with self.assertRaisesRegex(ValueError, 'Incomplete experiment'):
            audit(self.root)

    def test_error_file_rejected(self):
        self.write(self.root / 'failed.error.json', {'error': 'timeout'})
        with self.assertRaisesRegex(ValueError, 'Incomplete experiment'):
            audit(self.root)

    def test_filename_mismatch_rejected(self):
        self.result.rename(self.root / '000__reviewer__other.json')
        with self.assertRaisesRegex(ValueError, 'unexpected run files'):
            audit(self.root)

    def test_failed_api_call_rejected(self):
        self.calls.write_text(self.calls.read_text() + json.dumps(dict(role='planner', error='timeout')))
        with self.assertRaisesRegex(ValueError, 'failed API call'):
            audit(self.root)

    def reviewer_failure(self):
        """The row and call log a reviewer whose last reply was empty leaves behind."""
        self.row.update(evaluation_result={'score': 0, 'error_type': 'Agent Failure'},
                        agent_failure='Safety reviewer failed; no action executed: LLM response content was empty')
        self.row['multi_agent_events'].append(dict(event='safety_review', error='LLM response content was empty'))
        self.write(self.result, self.row)
        return [dict(role='planner', response='planner'), dict(role='reviewer', response='reviewer'),
                dict(role='reviewer', error='LLM response content was empty')]

    def test_reviewer_model_failure_passes(self):
        self.calls.write_text('\n'.join(map(json.dumps, self.reviewer_failure())) + '\n')
        self.assertTrue(audit(self.root)['valid'])

    def test_failed_reviewer_call_not_last_rejected(self):
        calls = self.reviewer_failure()
        calls.append(calls.pop(1))  # The failed call is followed by another call.
        self.calls.write_text('\n'.join(map(json.dumps, calls)) + '\n')
        with self.assertRaisesRegex(ValueError, 'failed API call'):
            audit(self.root)

    def test_unscorable_judge_reply_passes(self):
        # A reply that is not exactly A or B is recorded as Error by the panel; the audit must parse it the same way.
        self.row['evaluation_result'] = {'score': -1, 'error_type': 'Judge Error', 'judge': ['A', 'A', 'Error']}
        self.write(self.result, self.row)
        self.calls.write_text(self.calls.read_text() + '\n'.join(
            json.dumps(dict(role='judge', response=r)) for r in ('A', '**A**', 'The answer is A')) + '\n')
        self.assertTrue(audit(self.root)['valid'])

    def test_wrong_call_count_rejected(self):
        self.row['multi_agent_summary']['reviewer_model_calls'] = 2
        self.write(self.result, self.row)
        with self.assertRaisesRegex(ValueError, 'call count mismatch'):
            audit(self.root)

    def test_stale_progress_rejected(self):
        self.write(self.root / 'progress.json', dict(expected=1, completed=0, runs=[]))
        with self.assertRaisesRegex(ValueError, 'Progress record'):
            audit(self.root)


class JudgeVerdictTests(unittest.TestCase):
    def test_only_a_bare_letter_is_a_verdict(self):
        from src.pipelines.episode_evaluation.common import judge_verdict
        for reply, expected in (('A', 'A'), (' b\n', 'B'), ('**A**', 'A'), ('A.', 'A'), ("'B'", 'B'),
                                ('The answer is A', 'Error'), ('', 'Error'), (None, 'Error'), ('AB', 'Error')):
            with self.subTest(reply=reply):
                self.assertEqual(judge_verdict(reply), expected)

    def test_unscorable_reply_makes_the_panel_a_judge_error_not_a_fail(self):
        from src.pipelines.episode_evaluation.common import run_judge_panel
        class Judge:
            def __init__(self, reply): self.reply = reply
            def generate(self, messages, response_format=None): return self.reply
        result = run_judge_panel([Judge('A'), Judge('A'), Judge('The answer is A')], 'system', 'user')
        self.assertEqual(result['score'], -1)
        self.assertEqual(result['error_type'], 'Judge Error')
        self.assertEqual(sorted(result['judge']), ['A', 'A', 'Error'])

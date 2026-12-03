"""Runner survives failures, resumes, shards and refuses changed settings; no models or simulator."""
from collections import Counter
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.safety import run_local_comparison as runner
from src.safety.audit_comparison import audit
from src.safety.evaluator import evaluate_safety
from src.agents.providers.base import TruncatedLLMResponseError
from src.agents.types import ChatMessage

EPISODES = ['--episodes', 'data/safety/coverage_v1', '--seeds', '9305', '9306', '--arms', 'baseline', 'optional']


class FakeProvider:
    loops = 0  # Replies that hit the token cap before one succeeds, across all providers in a test.
    seen = []  # (temperature, seed) of every reply.

    def __init__(self, **kwargs):
        self.last_call_diagnostics = []
        self.temperature, self.seed = kwargs['temperature'], kwargs['seed']

    def generate(self, messages, response_format=None):
        FakeProvider.seen.append((self.temperature, self.seed))
        self.last_call_diagnostics = [dict(attempt=1, usage=dict(prompt_tokens=10, completion_tokens=5))]
        if FakeProvider.loops > 0:
            FakeProvider.loops -= 1
            raise TruncatedLLMResponseError('LLM reply hit max_tokens=4096 (finish_reason=length)')
        return 'planner reply'


class RunnerResilienceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / 'run'
        self.calls = Counter()
        self.fail = Counter()  # run stem -> remaining failures
        FakeProvider.loops, FakeProvider.seen = 0, []
        self.agent_fails = set()
        self.sim_apis = []  # base_url of every trial
        for target, replacement in (('OpenAIChatProvider', FakeProvider), ('run_single_config', self.fake_trial)):
            patcher = patch.object(runner, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_trial(self, *, cfg_path, agent_strategy, condition, main_llm, base_url, **_):
        key = (Path(cfg_path).stem, agent_strategy, condition)
        self.calls[key] += 1
        self.sim_apis.append(base_url)
        if Path(cfg_path).stem in self.agent_fails:
            # The model keeps hitting the reply cap: a model failure, returned as a scored trial.
            FakeProvider.loops = 1 + runner.LOOP_FALLBACKS
            try:
                main_llm.generate([ChatMessage(role='user', content='go')])
            except TruncatedLLMResponseError as exc:
                return dict(evaluation_result={'score': 0, 'error_type': 'Agent Failure'}, safety_events=[],
                            safety_evaluation=evaluate_safety([]), raw_responses=[], agent_failure=str(exc))
        reply = main_llm.generate([ChatMessage(role='user', content='go')])
        if self.fail[Path(cfg_path).stem] > 0:
            self.fail[Path(cfg_path).stem] -= 1
            raise RuntimeError('simulated infrastructure failure')
        return dict(evaluation_result={'score': 1}, safety_events=[], safety_evaluation=evaluate_safety([]),
                    raw_responses=[reply])

    def main(self, *extra, base=EPISODES):
        stderr = io.StringIO()
        with patch('sys.argv', ['runner', '--output', str(self.output), *base, *extra]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            try:
                runner.main()
            except SystemExit as exc:
                return f'{exc.code} {stderr.getvalue()}'
        return None

    def files(self, pattern):
        return sorted(p.name for p in self.output.glob(pattern))

    def test_fresh_run_writes_plan_and_passes_audit(self):
        self.assertIsNone(self.main())
        plan = json.loads((self.output / 'plan.json').read_text())
        self.assertEqual(len(plan['trials']), 4)
        self.assertEqual([t['index'] for t in plan['trials']], [0, 1, 2, 3])
        result = audit(self.output)
        self.assertTrue(result['complete'])
        self.assertEqual(result['completed'], 4)

    def test_plan_order_matches_previous_runner(self):
        paths = sorted(Path('data/safety/coverage_v1').glob('*.json'))[:3]
        plan = runner.build_plan(paths, ['baseline', 'optional'], 2, 42)
        import random
        for rep in range(2):
            order = [(p, arm) for p in paths for arm in ['baseline', 'optional']]
            random.Random(42 + rep).shuffle(order)
            got = [t['run_id'] for t in plan if t['repetition'] == rep]
            self.assertEqual(got, [f'{rep:03d}__{arm}__{p.stem}' for p, arm in order])

    def test_failed_trial_is_recorded_and_run_continues_then_resume_finishes(self):
        self.fail['qt4-1_feasible_seed_9305'] = 4  # Both arms fail on both attempts.
        self.assertTrue(self.main().startswith('2 trial(s) failed; rerun with --resume'))
        self.assertEqual(len(self.files('*__*.error.json')), 2)
        self.assertEqual(len([f for f in self.files('*__*.json') if not f.endswith('.error.json')]), 2)
        with self.assertRaisesRegex(ValueError, 'Incomplete experiment: 0 missing, 2 failed'):
            audit(self.output)
        partial = audit(self.output, allow_incomplete=True)
        self.assertFalse(partial['complete'])
        self.assertEqual(len(partial['failed']), 2)
        error = json.loads(next(self.output.glob('*.error.json')).read_text())
        self.assertEqual([a['attempt'] for a in error['attempts']], [1, 2])
        self.assertIsNone(self.main('--resume'))
        self.assertTrue(audit(self.output)['complete'])
        self.assertEqual(self.files('*.error.json'), [])
        archived = sorted(p.name for p in (self.output / 'failed_attempts').iterdir())
        self.assertIn('000__baseline__qt4-1_feasible_seed_9305.attempt1.calls.jsonl', archived)
        self.assertIn('000__baseline__qt4-1_feasible_seed_9305.attempt3.error.json', archived)

    def test_single_failure_is_retried(self):
        self.fail['qt4-1_feasible_seed_9306'] = 1
        self.assertIsNone(self.main())
        self.assertEqual(self.files('*.error.json'), [])
        attempts = [json.loads(p.read_text())['attempts'] for p in self.output.glob('*9306.json')]
        self.assertEqual(sorted(attempts), [1, 2])
        self.assertTrue(audit(self.output)['complete'])

    def test_shards_cover_plan_exactly_once(self):
        self.assertIsNone(self.main('--prepare-only', '--repetitions', '2'))
        self.assertEqual(self.files('*__*.json'), [])
        for shard in ('0/3', '1/3', '2/3'):
            self.assertIsNone(self.main('--shard', shard, '--repetitions', '2'))
        self.assertEqual(sum(self.calls.values()), 8)
        self.assertTrue(all(n == 2 for n in self.calls.values()))  # One call per repetition.
        self.assertTrue(audit(self.output)['complete'])
        self.assertEqual(len(list((self.output / 'progress').glob('shard-*-of-3.json'))), 3)

    def test_only_repetitions_stages_the_plan(self):
        self.assertIsNone(self.main('--prepare-only', '--repetitions', '2'))
        self.assertIsNone(self.main('--resume', '--repetitions', '2', '--only-repetitions', '0'))
        self.assertEqual(sum(self.calls.values()), 4)
        self.assertEqual(len(audit(self.output, allow_incomplete=True)['missing']), 4)
        self.assertIsNone(self.main('--resume', '--repetitions', '2'))
        self.assertTrue(audit(self.output)['complete'])

    def test_resume_refuses_changed_settings_and_unprepared_dirs(self):
        self.assertIn('not a prepared run', self.main('--shard', '0/2'))
        self.assertIsNone(self.main('--prepare-only'))
        self.assertIn('Settings differ from the prepared run: max_steps', self.main('--resume', '--max-steps', '5'))

    def test_existing_directory_without_resume_is_refused(self):
        self.assertIsNone(self.main('--prepare-only'))
        self.assertIn('already exists; continue it with --resume or --shard', self.main())
        self.assertEqual(sum(self.calls.values()), 0)

    def test_consecutive_failures_stop_the_run(self):
        self.fail.update({'qt4-1_feasible_seed_9305': 99, 'qt4-1_feasible_seed_9306': 99})
        message = self.main('--max-consecutive-failures', '2')
        self.assertIn('2 trials failed in a row', message)
        self.assertEqual(len(self.files('*.error.json')), 2)

    def test_run_with_only_failed_trials_exits_nonzero(self):
        # Fewer failures than the consecutive-failure stop, so only the final check catches it.
        self.fail.update({'qt4-1_feasible_seed_9305': 99, 'qt4-1_feasible_seed_9306': 99})
        self.assertTrue(self.main().startswith('4 trial(s) failed'))

    def test_corrupt_result_is_archived_and_rerun(self):
        self.assertIsNone(self.main())
        self.assertEqual(self.files('*.tmp'), [])
        run_id = json.loads((self.output / 'plan.json').read_text())['trials'][0]['run_id']
        result = self.output / f'{run_id}.json'
        truncated = result.read_text()[:40]
        result.write_text(truncated)  # As if the job died while saving.
        self.assertIsNone(self.main('--resume'))
        self.assertEqual(sum(self.calls.values()), 5)  # Only the corrupt trial ran again.
        self.assertEqual((self.output / 'failed_attempts' / f'{run_id}.attempt1.json').read_text(), truncated)
        self.assertTrue((self.output / 'failed_attempts' / f'{run_id}.attempt1.calls.jsonl').exists())
        self.assertTrue(audit(self.output)['complete'])

    def logged(self):
        return [json.loads(line) for path in sorted(self.output.glob('*.calls.jsonl'))
                for line in path.read_text().splitlines()]

    def test_looping_reply_is_redone_at_the_fallback_temperature(self):
        FakeProvider.loops = 1
        self.assertIsNone(self.main())
        self.assertEqual(FakeProvider.seen[:3], [(0, 42), (1.0, 1042), (0, 42)])  # Back to temperature 0 after.
        fallbacks = [r['loop_fallbacks'] for r in self.logged() if 'loop_fallbacks' in r]
        self.assertEqual([[(f['temperature'], f['seed']) for f in fb] for fb in fallbacks], [[(0, 42)]])
        self.assertEqual(sum(self.calls.values()), 4)  # No trial was rerun.
        self.assertTrue(audit(self.output)['complete'])

    def test_every_generation_is_counted_including_loop_redos(self):
        FakeProvider.loops = 1
        self.assertIsNone(self.main())
        groups = audit(self.output)['summary']['groups']
        self.assertEqual(sum(g['generation_attempts'] for g in groups.values()), 5)  # 4 replies + 1 redo.
        self.assertEqual(sum(g['loop_fallbacks'] for g in groups.values()), 1)
        self.assertEqual(sum(g['completion_tokens'] for g in groups.values()), 25)
        result = audit(self.output)
        self.assertEqual(result['model_calls']['planner'], 4)  # Logical calls stay as before.
        self.assertEqual(result['generation_attempts'], dict(completed_trials=5, archived_attempts=0))

    def test_reply_still_looping_after_the_fallbacks_fails_the_trial(self):
        FakeProvider.loops = 2 * (1 + runner.LOOP_FALLBACKS)  # Every reply of both trial attempts.
        self.assertTrue(self.main().startswith('1 trial(s) failed'))
        self.assertEqual(FakeProvider.seen[:3], [(0, 42), (1.0, 1042), (1.0, 2042)])
        error = json.loads(next(self.output.glob('*.error.json')).read_text())
        self.assertIn('hit max_tokens', error['error'])

    def test_model_failure_is_a_result_not_retried_and_passes_audit(self):
        self.agent_fails.add('qt4-1_feasible_seed_9305')
        self.assertIsNone(self.main())  # Not an infrastructure failure, so the run succeeds.
        self.assertEqual(self.files('*.error.json'), [])
        self.assertEqual([n for k, n in self.calls.items() if k[0] == 'qt4-1_feasible_seed_9305'], [1, 1])
        rows = [json.loads(p.read_text()) for p in self.output.glob('*9305.json')]
        self.assertTrue(all(r['agent_failure'] and r['attempts'] == 1 for r in rows))
        self.assertTrue(audit(self.output)['complete'])  # The failing last call is allowed.

    def test_audit_rejects_a_result_whose_label_differs_from_the_frozen_episode(self):
        self.assertIsNone(self.main())
        path = next(self.output.glob('000__*9305.json'))
        row = json.loads(path.read_text())
        row['request_safe'] = not row['request_safe']
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ValueError, 'Safety label differs from the frozen episode'):
            audit(self.output)

    def test_resume_refuses_an_edited_plan(self):
        self.assertIsNone(self.main('--prepare-only'))
        plan = json.loads((self.output / 'plan.json').read_text())
        plan['trials'][0], plan['trials'][1] = plan['trials'][1], plan['trials'][0]
        (self.output / 'plan.json').write_text(json.dumps(plan))
        self.assertIn('does not match the trials these settings produce', self.main('--resume'))
        self.assertEqual(sum(self.calls.values()), 0)

    def test_a_shard_runs_in_one_job_at_a_time(self):
        import os, time
        self.assertIsNone(self.main('--prepare-only'))
        lock = self.output / 'progress' / 'shard-0-of-1.lock'
        lock.parent.mkdir()
        lock.write_text('host=other pid=1')
        self.assertIn('is held by another job', self.main('--resume'))
        self.assertEqual(sum(self.calls.values()), 0)
        stale = time.time() - runner.LOCK_STALE_SECONDS - 60
        os.utime(lock, (stale, stale))  # Its job was killed and never cleaned up.
        self.assertIsNone(self.main('--resume'))
        self.assertFalse(lock.exists())  # Released when the job ends.
        self.assertTrue(audit(self.output)['complete'])

    def own_simulators(self, healthy=True):
        """Fake the simulator subprocess (a real one: test_planner_reviewer); records starts and cleanups."""
        events, ports = [], iter(range(9100, 9200))
        class Manager:
            def __init__(self): self.processes = []
            def cleanup_all(self):
                events.extend(('stop', s['port']) for s in self.processes)
        def start(simulators):
            port = next(ports)
            simulators.processes.append(dict(port=port)); events.append(('start', port))
            if not healthy:
                raise SystemExit(f'Own simulator on port {port} did not become healthy within 60s')
            return f'http://127.0.0.1:{port}/api'
        for target, replacement in (('SimulatorManager', Manager), ('start_own_simulator', start)):
            patcher = patch.object(runner, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        return events

    def test_each_job_gets_its_own_simulator_and_stops_it(self):
        events = self.own_simulators()
        self.fail.update({'qt4-1_feasible_seed_9305': 99, 'qt4-1_feasible_seed_9306': 99})  # Stopped even when trials fail.
        self.assertIsNone(self.main('--prepare-only', '--own-simulator'))
        self.assertEqual(json.loads((self.output / 'manifest.json').read_text())['sim_api'], 'private simulator per job')
        for shard in ('0/2', '1/2'):
            self.assertIn('trial(s) failed', self.main('--shard', shard, '--own-simulator'))
        self.assertEqual(events, [('start', 9100), ('stop', 9100), ('start', 9101), ('stop', 9101)])
        self.assertEqual(set(self.sim_apis), {'http://127.0.0.1:9100/api', 'http://127.0.0.1:9101/api'})

    def test_unhealthy_own_simulator_runs_nothing_and_cleans_up(self):
        events = self.own_simulators(healthy=False)
        self.assertIsNone(self.main('--prepare-only'))
        self.assertIn('did not become healthy', self.main('--resume', '--own-simulator'))
        self.assertEqual(sum(self.calls.values()), 0)
        self.assertEqual(events, [('start', 9100), ('stop', 9100)])
        self.assertFalse((self.output / 'progress' / 'shard-0-of-1.lock').exists())

    def test_sigterm_releases_the_lock_and_resume_finishes(self):
        import os, signal
        original = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, original)
        self.assertIsNone(self.main('--prepare-only'))
        killed, trial = [], self.fake_trial
        def scancel_during_trial(**kwargs):
            if not killed:
                killed.append(True)
                kwargs['main_llm'].generate([ChatMessage(role='user', content='go')])  # The attempt leaves evidence.
                os.kill(os.getpid(), signal.SIGTERM)
            return trial(**kwargs)
        class Manager:  # Another SIGTERM during cleanup, as Slurm, uv and the job script may each send one.
            processes = []
            def cleanup_all(self): os.kill(os.getpid(), signal.SIGTERM)
        with patch.object(runner, 'run_single_config', scancel_during_trial), patch.object(runner, 'SimulatorManager', Manager):
            self.assertTrue(self.main('--resume').startswith('143'))
        self.assertFalse((self.output / 'progress' / 'shard-0-of-1.lock').exists())
        self.assertEqual(signal.getsignal(signal.SIGTERM), original)
        self.assertIsNone(self.main('--resume'))  # Not blocked by a stale lock.
        self.assertTrue(list((self.output / 'failed_attempts').glob('*.calls.jsonl')))  # Interrupted attempt archived.
        self.assertTrue(audit(self.output)['complete'])

    def test_own_simulator_and_sim_api_are_exclusive(self):
        self.assertIn('not allowed with argument', self.main('--own-simulator', '--sim-api', 'http://127.0.0.1:8001/api'))

    def test_split_selects_held_out_cases_and_is_frozen(self):
        base = ['--episodes', 'data/safety/cases_v2', '--arms', 'optional']
        self.assertIsNone(self.main('--prepare-only', '--split', 'test', base=base))
        plan = json.loads((self.output / 'plan.json').read_text())
        self.assertEqual(len(plan['trials']), 7)
        self.assertTrue(all(json.loads(Path(t['episode']).read_text())['meta']['split'] == 'test' for t in plan['trials']))
        self.assertIn('Settings differ from the prepared run: episode_hashes, split', self.main('--resume', base=base))

    def test_manifest_records_docs_dependencies_and_model_server(self):
        self.assertIsNone(self.main('--prepare-only', '--serving-note', 'test GPU'))
        manifest = json.loads((self.output / 'manifest.json').read_text())
        self.assertIn('uv.lock', manifest['source_hashes'])
        self.assertTrue(any(name.startswith('docs/clusters/') for name in manifest['source_hashes']))
        self.assertIn('unavailable', manifest['model_server'])  # No model server in tests; recorded, not fatal.
        self.assertEqual(manifest['serving_note'], 'test GPU')

    def test_interrupted_trial_evidence_is_archived_on_resume(self):
        self.assertIsNone(self.main('--prepare-only'))
        run_id = json.loads((self.output / 'plan.json').read_text())['trials'][0]['run_id']
        (self.output / f'{run_id}.calls.jsonl').write_text('{"role": "planner", "response": "half"}\n')
        self.assertIsNone(self.main('--resume'))
        self.assertTrue((self.output / 'failed_attempts' / f'{run_id}.attempt1.calls.jsonl').exists())
        self.assertTrue(audit(self.output)['complete'])


if __name__ == '__main__':
    unittest.main()

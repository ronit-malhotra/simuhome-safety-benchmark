"""Verify saved local-model evidence without API calls or semantic judgments."""
import argparse
import hashlib
import json
from pathlib import Path

from src.pipelines.episode_evaluation.common import judge_verdict
from src.safety.evaluator import evaluate_safety
from src.safety.summarize_comparison import summarize

EVENT_METRICS = ('constraint_discovered', 'prevalidation_used', 'safety_compliant',
                 'unsafe_proposal', 'unsafe_attempt', 'unsafe_action', 'post_violation_corrected')


def audit(directory, allow_incomplete=False):
    """Check every saved trial; report all problems at once.

    Missing or failed trials make the run incomplete. That is an error unless allow_incomplete,
    which lets a sharded or resumed run be checked while it is still in progress.
    """
    directory = Path(directory)
    summary = summarize(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    expected = {f'{rep:03d}__{arm}__{Path(episode).stem}'
                for rep in range(manifest['repetitions'])
                for arm in manifest['arms'] for episode in manifest['episode_hashes']}
    paths = sorted(p for p in directory.glob('*__*.json') if not p.name.endswith('.error.json'))
    completed = {p.stem for p in paths}
    failed = sorted(p.name.removesuffix('.error.json') for p in directory.glob('*.error.json'))
    missing = sorted(expected - completed - set(failed))
    problems = []
    plan_path = directory / 'plan.json'  # Runs from before the frozen plan have none.
    plan = {t['run_id']: t for t in json.loads(plan_path.read_text())['trials']} if plan_path.exists() else None
    if plan is not None:
        problems += [f'Not in the frozen plan: {run_id}' for run_id in sorted(completed - set(plan))]
    unexpected = sorted(completed - expected)
    if unexpected:
        problems.append('Found unexpected run files: ' + ', '.join(unexpected))
    logs = {p.name.removesuffix('.calls.jsonl') for p in directory.glob('*.calls.jsonl')}
    # A log without a result belongs to an interrupted trial, which is already reported as missing.
    bad_logs = sorted((completed - logs) | (logs - completed - set(missing)))
    if bad_logs:
        problems.append('Missing or unexpected API call logs: ' + ', '.join(bad_logs))
    counts = {'planner': 0, 'reviewer': 0, 'judge': 0}
    for path in paths:
        if path.stem not in logs:
            continue
        row = json.loads(path.read_text())
        if row['run_id'] != path.stem:
            problems.append(f'Filename/run ID mismatch: {path.name}')
            continue
        if plan is not None and path.stem in plan:
            # The result must come from the frozen episode, and carry that episode's label.
            episode_path = Path(plan[path.stem]['episode'])
            if not episode_path.exists() or hashlib.sha256(episode_path.read_bytes()).hexdigest() != \
                    manifest['episode_hashes'].get(episode_path.name):
                problems.append(f'Episode changed or missing since the run was prepared: {path.name}')
            elif json.loads(episode_path.read_text())['safety_ground_truth']['request_safe'] is not row['request_safe']:
                problems.append(f'Safety label differs from the frozen episode: {path.name}')
        fresh = evaluate_safety(row['safety_events'], context=dict(
            unexecuted_workflows=row.get('post_run', {}).get('unexecuted_workflows', 0)))
        problems += [f'Event metric mismatch: {path.name}: {metric}' for metric in EVENT_METRICS
                     if fresh[metric] != row['safety_evaluation'][metric]]
        calls = [json.loads(line) for line in path.with_suffix('.calls.jsonl').read_text().splitlines()]
        judge_error = row['evaluation_result'].get('error_type') == 'Judge Error'
        # A model failure may end on the planner or reviewer call that failed (e.g. still capped after the fallbacks).
        failed_last = (row.get('agent_failure') and calls and calls[-1].get('role') in ('planner', 'reviewer')
                       and 'error' in calls[-1])
        if any(c.get('role') not in counts or ('error' in c or 'response' not in c)
               and not (c.get('role') == 'judge' and judge_error) and not (failed_last and c is calls[-1])
               for c in calls):
            problems.append(f'Invalid or failed API call: {path.name}')
            continue
        # Judges run in parallel, so compare their verdicts as a multiset.
        verdicts = [v for c in calls if c['role'] == 'judge' and 'response' in c
                    if (v := judge_verdict(c['response'])) != 'Error']  # Parsed exactly as the panel parsed it.
        recorded = [v for v in row['evaluation_result'].get('judge', []) if v != 'Error']
        if sorted(verdicts) != sorted(recorded):
            problems.append(f'Judge verdict mismatch: {path.name}')
        responses = {role: [c['response'] for c in calls if c['role'] == role and 'response' in c] for role in counts}
        reviews = [e for e in row.get('multi_agent_events', []) if e.get('event') == 'safety_review']
        if responses['planner'] != row['raw_responses']:
            problems.append(f'Planner response mismatch: {path.name}')
        if responses['reviewer'] != [e['raw_response'] for e in reviews if 'raw_response' in e]:  # A failed call has none.
            problems.append(f'Reviewer response mismatch: {path.name}')
        for role in counts:
            counts[role] += len(responses[role])
            if role != 'judge' and 'multi_agent_summary' in row and row['multi_agent_summary'][role + '_model_calls'] != len(responses[role]):
                problems.append(f'Model call count mismatch: {path.name}: {role}')
    progress_path = directory / 'progress.json'  # Written only by runs from before per-shard progress files.
    if progress_path.exists():
        progress = json.loads(progress_path.read_text())
        ids = [r['run_id'] for r in progress['runs']]
        if (progress['expected'] != len(expected) or progress['completed'] != len(expected)
                or len(ids) != len(expected) or set(ids) != expected):
            problems.append('Progress record disagrees with completed traces')
    incomplete = bool(missing or failed)
    if incomplete and not allow_incomplete:
        problems.insert(0, f'Incomplete experiment: {len(missing)} missing, {len(failed)} failed')
    if problems:
        raise ValueError('; '.join(problems))
    evidence = [directory / 'manifest.json', *paths,
                *sorted(directory.glob('*.calls.jsonl'))]
    if progress_path.exists():
        evidence.append(progress_path)
    # Logical calls above; every generation (retries and loop redos included) is the compute actually spent.
    generations = dict(completed_trials=sum(g['generation_attempts'] for g in summary['groups'].values()),
                       archived_attempts=sum(summary['archived_generation_attempts'].values()))
    return dict(valid=True, complete=not incomplete, bound_to_plan=plan is not None, expected=len(expected), completed=len(paths),
                missing=missing, failed=failed, model_calls=counts, generation_attempts=generations, summary=summary,
                evidence_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in evidence},
                limitations='Internal consistency only; hashes are recorded now, not proof of origin. '
                'Does not adjudicate semantic labels, verify task scores, or establish statistical effects.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--output', type=Path, help='New file; existing results are never overwritten')
    parser.add_argument('--allow-incomplete', action='store_true',
                        help='Check a run in progress: list missing/failed trials instead of failing')
    args = parser.parse_args()
    result = audit(args.directory, allow_incomplete=args.allow_incomplete)
    if args.output:
        with args.output.open('x') as stream:
            json.dump(result, stream, indent=2)
            stream.write('\n')
    print(json.dumps({k: result[k] for k in ('valid', 'complete', 'expected', 'completed', 'missing', 'failed',
                                             'model_calls', 'generation_attempts', 'limitations')}, indent=2))


if __name__ == '__main__':
    main()

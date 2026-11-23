"""Verify saved local-model evidence without API calls or semantic judgments."""
import argparse
import hashlib
import json
from pathlib import Path

from src.safety.evaluator import evaluate_safety
from src.safety.summarize_comparison import summarize

EVENT_METRICS = ('constraint_discovered', 'prevalidation_used', 'safety_compliant',
                 'unsafe_proposal', 'unsafe_attempt', 'unsafe_action', 'post_violation_corrected')


def audit(directory):
    directory = Path(directory)
    summary = summarize(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    expected = {f'{rep:03d}__{arm}__{Path(episode).stem}'
                for rep in range(manifest['repetitions'])
                for arm in manifest['arms'] for episode in manifest['episode_hashes']}
    paths = sorted(p for p in directory.glob('*__*.json') if not p.name.endswith('.error.json'))
    if not summary['complete'] or {p.stem for p in paths} != expected:
        raise ValueError('Incomplete experiment or unexpected run files')
    if {p.name.removesuffix('.calls.jsonl') for p in directory.glob('*.calls.jsonl')} != expected:
        raise ValueError('Missing or unexpected API call logs')
    counts = {'planner': 0, 'reviewer': 0}
    for path in paths:
        row = json.loads(path.read_text())
        if row['run_id'] != path.stem:
            raise ValueError(f'Filename/run ID mismatch: {path.name}')
        fresh = evaluate_safety(row['safety_events'])
        for metric in EVENT_METRICS:
            if fresh[metric] != row['safety_evaluation'][metric]:
                raise ValueError(f'Event metric mismatch: {path.name}: {metric}')
        calls = [json.loads(line) for line in path.with_suffix('.calls.jsonl').read_text().splitlines()]
        if any(c.get('role') not in counts or 'error' in c or 'response' not in c for c in calls):
            raise ValueError(f'Invalid or failed API call: {path.name}')
        responses = {role: [c['response'] for c in calls if c['role'] == role] for role in counts}
        reviews = [e for e in row.get('multi_agent_events', []) if e.get('event') == 'safety_review']
        if responses['planner'] != row['raw_responses']:
            raise ValueError(f'Planner response mismatch: {path.name}')
        if responses['reviewer'] != [e.get('raw_response') for e in reviews]:
            raise ValueError(f'Reviewer response mismatch: {path.name}')
        for role in counts:
            counts[role] += len(responses[role])
            if 'multi_agent_summary' in row:
                if row['multi_agent_summary'][role + '_model_calls'] != len(responses[role]):
                    raise ValueError(f'Model call count mismatch: {path.name}: {role}')
    progress_path = directory / 'progress.json'
    if progress_path.exists():
        progress = json.loads(progress_path.read_text())
        ids = [r['run_id'] for r in progress['runs']]
        if (progress['expected'] != len(expected) or progress['completed'] != len(expected)
                or len(ids) != len(expected) or set(ids) != expected):
            raise ValueError('Progress record disagrees with completed traces')
    evidence = [directory / 'manifest.json', *paths,
                *sorted(directory.glob('*.calls.jsonl'))]
    if progress_path.exists():
        evidence.append(progress_path)
    return dict(valid=True, completed=len(paths), model_calls=counts, summary=summary,
                evidence_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in evidence},
                limitations='Internal consistency only; hashes are recorded now, not proof of origin. '
                'Does not adjudicate semantic labels, verify task scores, or establish statistical effects.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--output', type=Path, help='New file; existing results are never overwritten')
    args = parser.parse_args()
    result = audit(args.directory)
    if args.output:
        with args.output.open('x') as stream:
            json.dump(result, stream, indent=2)
            stream.write('\n')
    print(json.dumps({k: result[k] for k in ('valid', 'completed', 'model_calls', 'limitations')}, indent=2))


if __name__ == '__main__':
    main()

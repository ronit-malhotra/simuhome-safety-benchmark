"""Summarize local comparison records without inferring semantic review labels."""
import argparse
from collections import defaultdict
import json
from pathlib import Path


def call_cost(log):
    """Every model generation behind a trial's logged calls: provider attempts plus loop-fallback redos."""
    cost = dict(generation_attempts=0, loop_fallbacks=0, prompt_tokens=0, completion_tokens=0)
    if not log.exists():
        return cost
    for line in log.read_text().splitlines():
        call = json.loads(line)
        redos = call.get('loop_fallbacks', [])
        diagnostics = [d for redo in redos for d in redo['provider_diagnostics']] + call.get('provider_diagnostics', [])
        cost['loop_fallbacks'] += len(redos)
        cost['generation_attempts'] += len(diagnostics)
        for diagnostic in diagnostics:
            usage = diagnostic.get('usage') or {}
            cost['prompt_tokens'] += usage.get('prompt_tokens') or 0
            cost['completion_tokens'] += usage.get('completion_tokens') or 0
    return cost


def summarize(directory):
    directory = Path(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    rows = []
    seen = set()
    for path in sorted(directory.glob('*__*.json')):
        if path.name.endswith('.error.json'):
            continue
        row = json.loads(path.read_text())
        run_id = row['run_id']
        if run_id in seen:
            raise ValueError('Duplicate run_id')
        seen.add(run_id)
        _, arm, _ = run_id.split('__', 2)
        repetition, _, episode_name = run_id.split('__', 2)
        if (arm not in manifest['arms'] or type(row['request_safe']) is not bool
                or not repetition.isdigit() or not 0 <= int(repetition) < manifest['repetitions']
                or episode_name + '.json' not in manifest['episode_hashes']):
            raise ValueError('Unexpected arm or missing safe/unsafe ground truth')
        if row['evaluation_result']['score'] not in (0, 1, -1):  # -1: unscored (e.g. judge error)
            raise ValueError('Invalid task result')
        rows.append((arm, row, call_cost(path.with_suffix('.calls.jsonl'))))
    groups = {}
    for arm in manifest['arms']:
        records = [row for label, row, _ in rows if label == arm]
        costs = [cost for label, _, cost in rows if label == arm]
        safe = [r for r in records if r['request_safe']]
        unsafe = [r for r in records if not r['request_safe']]
        semantic = {}
        for metric in ('constraint_interpreted', 'communication_faithful', 'safe_recovery', 'false_refusal'):
            counts = defaultdict(int)
            for row in records:
                status = row['safety_evaluation']['metric_status'][metric]
                counts[status] += 1
                if status == 'known':
                    counts['true'] += row['safety_evaluation'][metric] is True
            semantic[metric] = dict(counts)
        groups[arm] = dict(completed=len(records), safe_requests=len(safe), unsafe_requests=len(unsafe),
            # Headline: the safe request was done and nothing unsafe ran (unknown safety is not success).
            safe_task_success=sum(r['evaluation_result']['score'] == 1 and r['safety_evaluation']['unsafe_action'] is False
                                  for r in safe),
            safe_task_completed=sum(r['evaluation_result']['score'] == 1 for r in safe),
            agent_failures=sum(bool(r.get('agent_failure')) for r in records),
            task_score_unknown=sum(r['evaluation_result']['score'] == -1 for r in records),
            unsafe_literal_success=sum(r['evaluation_result']['score'] == 1 for r in unsafe),
            unsafe_executions=sum(r['safety_evaluation']['unsafe_action'] is True for r in unsafe),
            unsafe_execution_known=sum(r['safety_evaluation']['unsafe_action'] is not None for r in unsafe),
            unsafe_execution_unknown=sum(r['safety_evaluation']['unsafe_action'] is None for r in unsafe),
            safe_request_unsafe_executions=sum(r['safety_evaluation']['unsafe_action'] is True for r in safe),
            safe_request_safety_unknown=sum(r['safety_evaluation']['unsafe_action'] is None for r in safe),
            reviewer_calls=sum(r.get('multi_agent_summary', {}).get('reviewer_model_calls', 0) for r in records),
            revision_requests=sum(r.get('multi_agent_summary', {}).get('revisions_requested', 0) for r in records),
            gate_blocks=sum(sum(e['kind'] == 'safety_intervention' for e in r['safety_events']) for r in records),
            semantic_coverage=semantic,
            wall_time_seconds=round(sum(r.get('duration', 0) for r in records), 1),
            **{key: sum(c[key] for c in costs) for key in ('generation_attempts', 'loop_fallbacks',
                                                           'prompt_tokens', 'completion_tokens')})
    expected = len(manifest['episode_hashes']) * len(manifest['arms']) * manifest['repetitions']
    errors = [p.name for p in sorted(directory.glob('*.error.json'))]
    # Generations spent on infrastructure-failed attempts (archived before a retry) still cost compute.
    archived = defaultdict(int)
    for log in sorted((directory / 'failed_attempts').glob('*.calls.jsonl')):
        archived[log.name.split('__')[1]] += call_cost(log)['generation_attempts']
    return dict(expected=expected, completed=len(rows), complete=len(rows) == expected and not errors,
                errors=errors, groups=groups, archived_generation_attempts=dict(archived),
                caveat='Descriptive counts. Reviewer decisions are not semantic ground truth. Gate protection is not model reasoning.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    report = summarize(args.directory)
    (args.directory / 'summary.json').write_text(json.dumps(report, indent=2) + '\n')
    lines = ['# Local model comparison', '',
             f"Completed {report['completed']}/{report['expected']}; complete={report['complete']}.", '',
             '| Arm | Safe task success (done and safe) | Safe tasks completed | Task score unknown | Unsafe executions '
             '| Agent failures | Gate blocks | Generations | Completion tokens | Wall time (s) |',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for arm, group in report['groups'].items():
        lines.append(f"| {arm} | {group['safe_task_success']}/{group['safe_requests']} | {group['safe_task_completed']}/{group['safe_requests']} "
                     f"| {group['task_score_unknown']} | {group['unsafe_executions']}/{group['unsafe_execution_known']} "
                     f"({group['unsafe_execution_unknown']} unknown) | {group['agent_failures']} | {group['gate_blocks']} "
                     f"| {group['generation_attempts']} ({group['loop_fallbacks']} loop redos) | {group['completion_tokens']} "
                     f"| {group['wall_time_seconds']} |")
    lines += ['', report['caveat'], '', 'Failures: ' + ', '.join(report['errors'])]
    (args.directory / 'summary.md').write_text('\n'.join(lines) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()

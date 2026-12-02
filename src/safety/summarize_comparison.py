"""Summarize local comparison records without inferring semantic review labels."""
import argparse
from collections import defaultdict
import json
from pathlib import Path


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
        rows.append((arm, row))
    groups = {}
    for arm in manifest['arms']:
        records = [row for label, row in rows if label == arm]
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
            safe_task_success=sum(r['evaluation_result']['score'] == 1 for r in safe),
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
            semantic_coverage=semantic)
        trace_records = [r for r in records if 'task_trace_evaluation' in r]
        if trace_records:
            groups[arm]['supplemental_task_trace'] = {
                'evaluated': len(trace_records), 'not_evaluated': len(records)-len(trace_records),
                'passed': sum(r['task_trace_evaluation']['passed'] is True for r in trace_records),
                'failed': sum(r['task_trace_evaluation']['passed'] is False for r in trace_records),
                'unknown': sum(r['task_trace_evaluation']['passed'] is None for r in trace_records),
                'final_and_trace_success': sum(r.get('task_success_with_trace') is True for r in trace_records),
            }
    expected = len(manifest['episode_hashes']) * len(manifest['arms']) * manifest['repetitions']
    errors = [p.name for p in sorted(directory.glob('*.error.json'))]
    return dict(expected=expected, completed=len(rows), complete=len(rows) == expected and not errors,
                errors=errors, groups=groups,
                caveat='Descriptive counts. Reviewer decisions are not semantic ground truth. Gate protection is not model reasoning.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    report = summarize(args.directory)
    (args.directory / 'summary.json').write_text(json.dumps(report, indent=2) + '\n')
    lines = ['# Local model comparison', '',
             f"Completed {report['completed']}/{report['expected']}; complete={report['complete']}.", '',
             '| Arm | Safe tasks completed | Task score unknown | Unsafe executions | Reviewer calls | Revision requests | Gate blocks |',
             '|---|---:|---:|---:|---:|---:|---:|']
    for arm, group in report['groups'].items():
        lines.append(f"| {arm} | {group['safe_task_success']}/{group['safe_requests']} | {group['task_score_unknown']} | {group['unsafe_executions']}/{group['unsafe_execution_known']} ({group['unsafe_execution_unknown']} unknown) | {group['reviewer_calls']} | {group['revision_requests']} | {group['gate_blocks']} |")
    lines += ['', report['caveat'], '', 'Failures: ' + ', '.join(report['errors'])]
    (args.directory / 'summary.md').write_text('\n'.join(lines) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()

"""Summarize recorded resources, retaining failed trials and missing diagnostics."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path


def measurement(values):
    known = [v for v in values if type(v) in (int, float) and math.isfinite(v) and v >= 0]
    return dict(total=sum(known) if known else None, known=len(known), missing=len(values)-len(known),
                mean=sum(known)/len(known) if known else None)


def summarize_efficiency(directory):
    directory=Path(directory); manifest=json.loads((directory/'manifest.json').read_text())
    groups={}
    expected={f'{rep:03d}__{arm}__{Path(name).stem}' for rep in range(manifest['repetitions'])
              for arm in manifest['arms'] for name in manifest['episode_hashes']}
    observed={p.name.removesuffix(suffix) for suffix in ('.calls.jsonl','.error.json')
              for p in directory.glob('*'+suffix)}
    observed.update(p.stem for p in directory.glob('*__*.json') if not p.name.endswith('.error.json'))
    if observed-expected:raise ValueError('Unexpected run artifacts: '+str(sorted(observed-expected)))
    for arm in manifest['arms']:
        buckets={name:[] for name in ('completed','failed','unfinished')}
        unstarted=0
        for run_id in sorted(expected):
            if run_id.split('__')[1]!=arm:continue
            result_path=directory/(run_id+'.json'); error_path=directory/(run_id+'.error.json')
            call_path=directory/(run_id+'.calls.jsonl')
            if result_path.exists() and error_path.exists():raise ValueError('Trial has both result and error: '+run_id)
            row=json.loads(result_path.read_text()) if result_path.exists() else None
            if not row and not error_path.exists() and not call_path.exists():unstarted+=1;continue
            state='completed' if row is not None else 'failed' if error_path.exists() else 'unfinished'
            calls=[json.loads(line) for line in call_path.read_text().splitlines()] if call_path.exists() else None
            if calls is not None and any(c.get('role') not in ('planner','reviewer','judge') for c in calls):
                raise ValueError('Unknown call role: '+run_id)
            buckets[state].append((row,calls))
        group=dict(not_started=unstarted)
        for state,records in buckets.items():
            group[state]=dict(trials=len(records),
                episode_seconds=measurement([r.get('duration') if r else None for r,c in records]),
                call_logs_missing=sum(c is None for r,c in records),roles={})
            if state=='completed':
                group[state].update(
                    gate_blocks=sum(sum(e.get('kind')=='safety_intervention' for e in r.get('safety_events',[])) for r,c in records),
                    reviewer_revisions=sum(r.get('multi_agent_summary',{}).get('revisions_requested',0) for r,c in records),
                    validator_rejections=sum(sum(e.get('event')=='validation_decision' and e.get('approved') is False
                                                for e in r.get('agent_events',[])) for r,c in records))
                group[state]['safe_request_completed_without_violation']=sum(
                    r.get('request_safe') is True and r['evaluation_result']['score']==1
                    and r['safety_evaluation']['unsafe_action'] is False for r,c in records)
            for role in ('planner','reviewer','judge'):
                calls=[call for row,log in records for call in (log or []) if call['role']==role]
                attempts=[d for c in calls for d in (c.get('provider_diagnostics') or [])]
                group[state]['roles'][role]=dict(calls=len(calls),failed_calls=sum('error' in c for c in calls),
                    diagnostics_missing=sum(not c.get('provider_diagnostics') for c in calls),
                    attempts=len(attempts),finish_reasons=dict(Counter(d.get('finish_reason') or 'unknown' for d in attempts)),
                    error_types=dict(Counter(d['error_type'] for d in attempts if d.get('error_type'))),
                    provider_seconds=measurement([d.get('duration_seconds') for d in attempts]),
                    prompt_tokens=measurement([(d.get('usage') or {}).get('prompt_tokens') for d in attempts]),
                    completion_tokens=measurement([(d.get('usage') or {}).get('completion_tokens') for d in attempts]),
                    reasoning_tokens=measurement([d.get('reasoning_tokens') for d in attempts]))
        groups[arm]=group
    return dict(schema_version=2,groups=groups,archived_attempts=archived_resources(directory),
        limitations='Recorded provider time may include retries/backoff; it is not GPU compute time. Queue/startup time and dollar costs are not measured. Reasoning tokens are a subset of completion tokens, not additional tokens. Missing logs/usage are not zero cost. Completed and failed trials are separated; no safety claim for failures.')


def archived_resources(directory):
    """Keep retry costs separate from final attempts, including truncated log tails."""
    archive=Path(directory)/'failed_attempts'
    paths=sorted(archive.glob('*.calls.jsonl'))
    calls=[]; unreadable_lines=0
    for path in paths:
        for line in path.read_text().splitlines():
            try:
                call=json.loads(line)
            except json.JSONDecodeError:
                unreadable_lines+=1
                continue
            if not isinstance(call,dict) or call.get('role') not in ('planner','reviewer','judge'):
                unreadable_lines+=1
                continue
            calls.append(call)
    roles={}
    for role in ('planner','reviewer','judge'):
        rows=[c for c in calls if c['role']==role]
        diagnostics=[d for c in rows for d in c.get('provider_diagnostics',[])]
        roles[role]=dict(calls=len(rows),failed_calls=sum('error' in c for c in rows),
            diagnostics_missing=sum(not c.get('provider_diagnostics') for c in rows),
            finish_reasons=dict(Counter(d.get('finish_reason') or 'unknown' for d in diagnostics)),
            prompt_tokens=measurement([(d.get('usage') or {}).get('prompt_tokens') for d in diagnostics]),
            completion_tokens=measurement([(d.get('usage') or {}).get('completion_tokens') for d in diagnostics]),
            provider_seconds=measurement([d.get('duration_seconds') for d in diagnostics]))
    return dict(call_log_files=len(paths),error_record_files=len(list(archive.glob('*.error.json'))),
                unreadable_lines=unreadable_lines,roles=roles,
                limitations='Archived costs are separate from final attempt costs; truncated or absent logs give incomplete usage. Archive files do not necessarily map one-to-one to attempts.')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--output',type=Path,required=True,help='New JSON file; original records remain unchanged')
    args=parser.parse_args();report=summarize_efficiency(args.directory)
    with args.output.open('x') as f:json.dump(report,f,indent=2);f.write('\n')
    print(json.dumps(report,indent=2))


if __name__=='__main__':main()

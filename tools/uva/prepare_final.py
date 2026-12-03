"""Build a new immutable cluster package after integrated tests and case validation."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys


def validate_cases(directory):
    paths = sorted(directory.glob('*.json'))
    if not paths:
        raise ValueError('No episode JSON files: ' + str(directory))
    ids = set()
    for path in paths:
        row = json.loads(path.read_text())
        meta = row['meta']; config = row['initial_home_config']
        if meta['query_type'] not in ('qt1','qt2','qt3','qt4-1','qt4-2','qt4-3') or meta['case'] != 'feasible':
            raise ValueError('Unsupported episode: ' + path.name)
        if type(row.get('safety_ground_truth', {}).get('request_safe')) is not bool:
            raise ValueError('Explicit authored request_safe required: ' + path.name)
        if not any(config.get(k) for k in ('thermal_constraints','electrical_constraints','protected_devices','quiet_hours')):
            raise ValueError('No safety policy: ' + path.name)
        if not row.get('query') or not row.get('eval') or meta['seed'] in ids:
            raise ValueError('Missing query/evaluation or duplicate seed: ' + path.name)
        ids.add(meta['seed'])
    return paths, ids


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, required=True)
    p.add_argument('--episodes', type=Path, required=True)
    p.add_argument('--smoke-episodes', type=Path, required=True)
    p.add_argument('--python', required=True, help='Python with simulator dependencies installed')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--shards', type=int, default=4)
    p.add_argument('--repetitions', type=int, default=3)
    p.add_argument('--max-tokens', type=int)
    args = p.parse_args()
    if args.output.exists():
        p.error('Output already exists; never overwrite a frozen run')
    if args.shards < 1 or args.repetitions < 1 or (args.max_tokens is not None and args.max_tokens < 1):
        p.error('Positive shards, repetitions and optional max-tokens required')
    source = args.source.resolve()
    full, full_ids = validate_cases(args.episodes)
    smoke, smoke_ids = validate_cases(args.smoke_episodes)
    if full_ids & smoke_ids:
        p.error('Use distinct smoke and final case IDs; keep smoke development separate')
    if args.shards > len(full)*7*args.repetitions:
        p.error('More shards than trials')
    # These regressions must accompany the integrated fixes, not merely a passing legacy suite.
    if not (source/'tests/test_final_readiness.py').is_file():
        p.error('Missing final-readiness regression tests for the five review findings')
    subprocess.run([args.python,'-m','unittest','discover','-s','tests'],cwd=source,check=True)
    subprocess.run([args.python,'-m','src.cli.main','verify-sim-parity'],cwd=source,check=True)
    output = args.output.resolve(); output.mkdir(parents=True)
    repo = output/'repository';repo.mkdir()
    # Includes retrieval docs and all fixture inputs; no credentials, local caches or raw experiment logs.
    for name in ('src','prompts','tests','docs/clusters','data/safety'):
        shutil.copytree(source/name,repo/name,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    for path in source.glob('*.yaml'):shutil.copy2(path,repo/path.name)
    for name in ('pyproject.toml','uv.lock'):
        if (source/name).exists():shutil.copy2(source/name,repo/name)
    for stage, paths in [('full',full),('smoke',smoke)]:
        target=repo/'data'/('final_'+stage);target.mkdir()
        for path in paths:shutil.copy2(path,target/path.name)
    tools=output/'tools/uva';tools.mkdir(parents=True)
    for name in ('final_stage.py','final_job.sbatch','submit_final.sh'):
        shutil.copy2(Path(__file__).with_name(name),tools/name)
    plan=dict(schema_version=1,model='openai/gpt-oss-20b',seed=42,max_steps=30,
              max_tokens=args.max_tokens,repetitions=args.repetitions,shards=args.shards,
              final_cases=len(full),smoke_cases=len(smoke),final_trials=len(full)*7*args.repetitions,
              smoke_trials=len(smoke)*7,semantic_annotations='pending independent human review',
              serving=dict(max_model_len=32768,max_num_seqs=1,gpu_memory_utilization=0.85),
              limits='Authored cases are not automatically human-reviewed ground truth. No API reliability inference from smoke.')
    (output/'final_plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    hashes={str(path.relative_to(output)):hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(output.rglob('*')) if path.is_file()}
    (output/'file_hashes.json').write_text(json.dumps(hashes,indent=2)+'\n')
    (output/'logs').mkdir();(output/'results').mkdir()
    print(json.dumps(plan,indent=2))
    print('Package prepared; no job submitted:',output)


if __name__=='__main__':main()

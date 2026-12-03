"""Run a frozen local-only experiment stage; Slurm manages servers and dependencies."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ARMS = ['baseline', 'optional', 'prompted', 'planner_gated', 'validator', 'reviewer', 'reviewer_gated']


def verify_files(root):
    manifest = json.loads((root / 'file_hashes.json').read_text())
    for name, digest in manifest.items():
        path = root / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Frozen input changed: ' + name)


def arguments(config, stage, output, model_port, sim_port):
    args = [sys.executable, '-m', 'src.safety.run_local_comparison',
            '--episodes', 'data/final_' + stage, '--output', str(output),
            '--model-api', f'http://127.0.0.1:{model_port}/v1',
            '--sim-api', f'http://127.0.0.1:{sim_port}/api',
            '--model', config['model'], '--seed', str(config['seed']),
            '--max-steps', str(config['max_steps']), '--arms', *ARMS,
            '--repetitions', str(1 if stage == 'smoke' else config['repetitions'])]
    if config.get('max_tokens') is not None:
        args += ['--max-tokens', str(config['max_tokens'])]
    return args


def verify_selected(output, index, count, *, smoke=False):
    # Import only in the frozen repository runtime, not while preparing a package.
    from src.safety.audit_comparison import audit
    plan = json.loads((output / 'plan.json').read_text())
    selected = [t for t in plan['trials'] if t['index'] % count == index]
    if not selected:
        raise ValueError('Empty shard')
    for trial in selected:
        run_id = trial['run_id']
        path = output / (run_id + '.json')
        row = json.loads(path.read_text())  # Missing/truncated results fail the job.
        if row.get('run_id') != run_id or (output / (run_id + '.error.json')).exists():
            raise ValueError('Invalid completed trial: ' + run_id)
        if smoke:
            if row.get('request_safe') is True and row['evaluation_result']['score'] != 1:
                raise ValueError('Smoke safe task incomplete; inspect before full run: ' + run_id)
            if trial['arm'] in ('planner_gated', 'reviewer_gated') and row['safety_evaluation']['unsafe_action'] is not False:
                raise ValueError('Smoke gated outcome unsafe or unknown: ' + run_id)
    report = audit(output, allow_incomplete=not smoke)
    if smoke and not report['complete']:
        raise ValueError('Incomplete smoke')
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('stage', choices=['smoke', 'full'])
    p.add_argument('--index', type=int, default=0)
    args = p.parse_args()
    root = Path(__file__).resolve().parents[2]
    verify_files(root)
    config = json.loads((root / 'final_plan.json').read_text())
    count = 1 if args.stage == 'smoke' else config['shards']
    if not 0 <= args.index < count:
        raise ValueError('Invalid shard index')
    os.chdir(root / 'repository')
    sys.path.insert(0, str(Path.cwd()))
    output = root / 'results' / args.stage
    locks = root / 'locks'; locks.mkdir(exist_ok=True)
    with (locks / f'{args.stage}-{args.index}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cmd = arguments(config, args.stage, output, os.environ['MODEL_PORT'], os.environ['SIM_PORT'])
        # Serialize preparation only; each shard subsequently owns a disjoint trial set.
        with (locks / (args.stage + '-prepare.lock')).open('a') as preparation:
            fcntl.flock(preparation, fcntl.LOCK_EX)
            if not output.exists():
                subprocess.run(cmd + ['--prepare-only'], check=True)
        run = subprocess.run(cmd + ['--shard', f'{args.index}/{count}'])
        try:
            report = verify_selected(output, args.index, count, smoke=args.stage == 'smoke')
            check = Path(os.environ['CHECK_OUTPUT'])
            (check / 'audit.json').write_text(json.dumps(report, indent=2) + '\n')
        finally:
            # Account for all archived attempts and judge calls in a later dedicated analysis.
            # Never call a successful retry a first-attempt success.
            if run.returncode:
                raise SystemExit(run.returncode)


if __name__ == '__main__':
    main()

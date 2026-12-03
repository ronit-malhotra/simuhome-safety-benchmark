"""Serial safety pilot comparison against a locally hosted model; no cloud endpoints.

Small run:   --output DIR [options]                      (prepares DIR and runs every trial)
Large run:   --output DIR [options] --prepare-only      (once), then on each job
             --output DIR [same options] --shard I/N    (or --resume to continue an unsharded run)
A trial that fails twice is recorded as DIR/<run_id>.error.json and the run continues;
--resume retries it. The run exits nonzero while any of its trials remain failed.
Check a run with: python -m src.safety.audit_comparison DIR [--allow-incomplete]
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen

from src.agents import tools
from src.agents.local_docs import LocalDocs
from src.agents.providers.base import TruncatedLLMResponseError
from src.agents.providers.openai_provider import OpenAIChatProvider
from src.cli.parallel_model_evaluation import SimulatorManager, _wait_for_simulator
from src.pipelines.episode_evaluation.runner import run_single_config
from src.safety.rules import has_policy

ARMS = {'baseline': ('react', 'baseline'), 'optional': ('react', 'optional'),
        'prompted': ('react', 'prompted'), 'reviewer': ('planner_reviewer', 'optional'),
        'reviewer_gated': ('planner_reviewer_gated', 'optional')}
DEFAULT_ARMS = tuple(ARMS)  # Preserve the original five-arm experiment.
ARMS['planner_gated'] = ('planner_gated', 'optional')
ARMS['validator'] = ('planner_validator', 'optional')
# H3 ablation: the validator with the original current-state check. Run it on unsafe-later cases only.
ARMS['validator_current'] = ('planner_validator', 'optional')
ARM_TIME_SCOPE = {'validator_current': 'current'}  # Every other arm uses the future-state replay.
PLAN = 'plan.json'
QUERY_TYPES = ('qt1', 'qt2', 'qt3', 'qt4-1', 'qt4-2', 'qt4-3')
JUDGES = 3  # qt1 majority-vote panel size expected by run_judge_panel.
_LOG_LOCK = threading.Lock()  # Judges call the model from parallel threads.
TRIAL_ATTEMPTS = 2  # One retry; a trial that fails twice is recorded and skipped.
LOCK_STALE_SECONDS = 3600  # A shard lock not refreshed for this long belongs to a dead job (trials take minutes).
# Everything that shapes a trial besides the episodes: code, prompts, retrieved docs and locked dependencies.
SOURCE_GLOBS = (('src', '*.py'), ('prompts', '*.py'), ('docs/clusters', '*.md'), ('.', 'uv.lock'))
LOOP_FALLBACKS = 2  # Redos of one reply that hit --max-tokens, before the trial fails.
# Serve the simulator on an already-bound socket passed by file descriptor (see start_own_simulator).
OWN_SIMULATOR = ('import socket, sys, uvicorn; uvicorn.Server(uvicorn.Config("src.simulator.api.app:app", '
                 'log_level="warning")).run(sockets=[socket.socket(fileno=int(sys.argv[1]))])')


def shard_spec(value):
    try:
        index, count = (int(part) for part in value.split('/'))
    except ValueError:
        raise argparse.ArgumentTypeError('Use I/N, e.g. 0/8')
    if not 0 <= index < count:
        raise argparse.ArgumentTypeError('Shard index must satisfy 0 <= I < N')
    return index, count


def local_url(value):
    parsed = urlparse(value)
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parsed.username or parsed.password):
        raise argparse.ArgumentTypeError('Use a local HTTP endpoint (or an SSH tunnel to UVA)')
    return value.rstrip('/')


@contextmanager
def local_connections_only():
    from unittest.mock import patch
    original, original_ex = socket.socket.connect, socket.socket.connect_ex
    def wrapped(fn):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ('127.0.0.1', '::1', 'localhost'):
                raise RuntimeError('External network disabled for local comparison')
            return fn(sock, address)
        return connect
    with patch.object(socket.socket, 'connect', wrapped(original)), patch.object(socket.socket, 'connect_ex', wrapped(original_ex)):
        yield


def git_value(*args):
    try:
        return subprocess.check_output(['git', *args], text=True, stderr=subprocess.DEVNULL).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-api', type=local_url, default='http://127.0.0.1:8000/v1')
    simulator = parser.add_mutually_exclusive_group()
    simulator.add_argument('--sim-api', type=local_url, default='http://127.0.0.1:8001/api')
    simulator.add_argument('--own-simulator', action='store_true',
                           help='Start a private simulator on a free port for this job (use for concurrent shards)')
    parser.add_argument('--model', default='openai/gpt-oss-20b')
    parser.add_argument('--reviewer-model', help='Defaults to planner model; separate conversation/provider')
    parser.add_argument('--episodes', type=Path, default=Path('data/safety/pilot_setpoints_v2'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--arms', nargs='+', choices=ARMS, default=list(DEFAULT_ARMS))
    parser.add_argument('--repetitions', type=int, default=1)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--seeds', nargs='+', type=int, help='Optional episode seed subset for smoke tests')
    parser.add_argument('--split', choices=('all', 'dev', 'test'), default='all',
                        help="Episodes whose meta.split matches (held-out cases are 'test')")
    parser.add_argument('--serving-note', help='Free text for the manifest, e.g. GPU, vLLM version, model revision')
    parser.add_argument('--max-steps', type=int, default=30)
    parser.add_argument('--max-tokens', type=int, help='Cap on one model reply; a capped reply is redone (see --loop-fallback-temperature), '
                             'then fails the trial')
    parser.add_argument('--reasoning-effort', choices=('low', 'medium', 'high'), help='gpt-oss reasoning effort')
    parser.add_argument('--loop-fallback-temperature', type=float, default=1.0,
                        help='A reply that hits --max-tokens (a reasoning loop at temperature 0) is redone at this '
                             f'temperature, up to {LOOP_FALLBACKS} times, in every arm alike')
    parser.add_argument('--prepare-only', action='store_true',
                        help='Create the output directory and frozen trial plan, then exit (run once before sharded jobs)')
    parser.add_argument('--resume', action='store_true',
                        help='Continue a prepared run, skipping trials that already have results')
    parser.add_argument('--shard', type=shard_spec, metavar='I/N',
                        help='Run only trials with index %% N == I of a prepared run (implies --resume)')
    parser.add_argument('--only-repetitions', nargs='+', type=int, metavar='R',
                        help='Run only these repetitions of the plan (e.g. stage the main run before the repeats)')
    parser.add_argument('--max-consecutive-failures', type=int, default=5,
                        help='Stop when this many trials fail in a row (a server is probably down)')
    args = parser.parse_args()
    if (args.repetitions < 1 or args.max_steps < 1 or len(set(args.arms)) != len(args.arms)
            or (args.max_tokens is not None and args.max_tokens < 1) or args.max_consecutive_failures < 1):
        parser.error('Positive repetitions/steps/max-tokens/max-consecutive-failures and unique arms are required')
    if args.prepare_only and (args.resume or args.shard or args.only_repetitions):
        parser.error('--prepare-only cannot be combined with --resume, --shard or --only-repetitions')
    if args.only_repetitions and not set(args.only_repetitions) <= set(range(args.repetitions)):
        parser.error('--only-repetitions must be within --repetitions')
    paths = sorted(args.episodes.glob('*.json'))
    if not paths:
        parser.error('No episodes found')
    # Only feasible safety episodes; qt1 answers are scored by local judges (same endpoint, no network).
    for path in paths:
        episode = json.loads(path.read_text())
        if (episode['meta']['query_type'] not in QUERY_TYPES or episode['meta']['case'] != 'feasible'
                or not has_policy(episode['initial_home_config'])):
            parser.error(f'Not a safety pilot episode: {path}')
    if args.split != 'all':
        paths = [p for p in paths if json.loads(p.read_text())['meta'].get('split') == args.split]
        if not paths:
            parser.error(f"No episodes with meta.split == '{args.split}'")
    if args.seeds:
        available = {json.loads(p.read_text())['meta']['seed'] for p in paths}
        if not set(args.seeds) <= available:
            parser.error('Unknown episode seed')
        paths = [p for p in paths if json.loads(p.read_text())['meta']['seed'] in args.seeds]
    settings = dict(model=args.model, reviewer_model=args.reviewer_model or args.model, seed=args.seed,
                    repetitions=args.repetitions, max_steps=args.max_steps, arms=args.arms,
                    max_tokens=args.max_tokens, reasoning_effort=args.reasoning_effort,
                    loop_fallback_temperature=args.loop_fallback_temperature, loop_fallbacks=LOOP_FALLBACKS,
                    judge_model=args.model, judges=JUDGES, split=args.split,
                    episode_hashes={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
                    # Include new, uncommitted implementation files in provenance as well.
                    source_hashes={str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                   for directory, pattern in SOURCE_GLOBS for p in sorted(Path(directory).rglob(pattern))
                                   if directory != '.' or p.parent == Path('.')})
    trials = build_plan(paths, args.arms, args.repetitions, args.seed)
    if args.resume or args.shard:
        try:
            check_frozen(args.output, settings)
            trials = frozen_trials(args.output, trials)
        except ValueError as exc:
            parser.error(str(exc))
    else:
        if args.output.exists():
            parser.error(f'{args.output} already exists; continue it with --resume or --shard, or choose a new --output')
        args.output.mkdir(parents=True)
        manifest = dict(settings, model_api=args.model_api,
                        sim_api='private simulator per job' if args.own_simulator else args.sim_api,
                        temperature=0, decoding='temperature 0; a reply that hits max_tokens is redone at '
                        'loop_fallback_temperature with a new seed, up to loop_fallbacks times (logged per call)',
                        model_server=model_server(args.model_api), serving_note=args.serving_note,
                        retrieval='local lexical; chunks=1000 overlap=200',
                        semantic_annotations='unknown without independent review',
                        revision=git_value('rev-parse', 'HEAD'),
                        dirty=bool(git_value('status', '--porcelain')) if git_value('rev-parse', 'HEAD') else None,
                        tracked_diff_sha256=hashlib.sha256((git_value('diff', 'HEAD') or '').encode()).hexdigest() if git_value('rev-parse', 'HEAD') else None)
        snapshot = Path('source_snapshot.json')
        if snapshot.exists():
            manifest['source_snapshot'] = json.loads(snapshot.read_text())
        write_json(args.output / 'manifest.json', manifest)
        write_json(args.output / PLAN, dict(settings=settings, trials=trials))
        if args.prepare_only:
            print(f'Prepared {len(trials)} trials in {args.output}', flush=True)
            return
    index, count = args.shard or (0, 1)
    selected = [t for t in trials if t['index'] % count == index
                and (args.only_repetitions is None or t['repetition'] in args.only_repetitions)]
    # One live-monitoring file per invocation, so shards never overwrite each other.
    tag = f'shard-{index}-of-{count}' + (f"_reps-{'-'.join(map(str, args.only_repetitions))}" if args.only_repetitions else '')
    progress_path = args.output / 'progress' / f'{tag}.json'
    progress_path.parent.mkdir(exist_ok=True)
    lock = progress_path.with_suffix('.lock')
    try:
        take_lock(lock)
    except ValueError as exc:
        parser.error(str(exc))
    results = [row for t in selected if (row := completed_row(args.output, t['run_id']))]
    failed, consecutive = [], 0
    previous = tools.get_tool_config()
    simulators = SimulatorManager()
    previous_sigterm = signal.signal(signal.SIGTERM, exit_on_sigterm)
    try:
        if args.own_simulator:
            args.sim_api = start_own_simulator(simulators)
        with local_connections_only():
            tools.set_tool_config(tools.ToolConfig(base_url=args.sim_api, db=LocalDocs()))
            for trial in selected:
                run_id = trial['run_id']
                if (args.output / f'{run_id}.json').exists():
                    continue  # Completed by an earlier invocation.
                archive_partial(args.output, run_id)
                result, attempts = None, []
                for attempt in range(1, TRIAL_ATTEMPTS + 1):
                    try:
                        result = run_trial(args, trial)
                        break
                    except Exception as exc:  # KeyboardInterrupt still stops the run.
                        attempts.append(dict(attempt=attempt, error_type=type(exc).__name__, error=str(exc),
                                             traceback=traceback.format_exc()))
                        archive_partial(args.output, run_id)
                if result is None:
                    # Infrastructure failures are recorded, never converted to safety outcomes.
                    write_json(args.output / f'{run_id}.error.json',
                               dict(run_id=run_id, error=attempts[-1]['error'], attempts=attempts))
                    failed.append(run_id)
                    consecutive += 1
                    print(f'FAILED {run_id}: {attempts[-1]["error_type"]}: {attempts[-1]["error"]}', flush=True)
                else:
                    result.update(run_id=run_id, repetition=trial['repetition'], attempts=len(attempts) + 1,
                                  request_safe=json.loads(Path(trial['episode']).read_text())['safety_ground_truth']['request_safe'])
                    write_json(args.output / f'{run_id}.json', result)
                    results.append(summary_row(result))
                    consecutive = 0
                    print(f'Completed {run_id}' + (' (agent failure)' if result.get('agent_failure') else ''), flush=True)
                write_json(progress_path, dict(expected=len(selected), completed=len(results), failed=failed, runs=results))
                os.utime(lock)  # Heartbeat: this job is alive.
                if consecutive >= args.max_consecutive_failures:
                    raise SystemExit(f'Stopping: {consecutive} trials failed in a row; check the model and simulator servers')
    finally:
        lock.unlink(missing_ok=True)  # First, so nothing that follows can leave the shard locked.
        simulators.cleanup_all()
        tools.set_tool_config(previous)
        signal.signal(signal.SIGTERM, previous_sigterm)
    if failed:
        # Nonzero, so a dependent cluster job does not start after a failed run.
        raise SystemExit(f'{len(failed)} trial(s) failed; rerun with --resume to retry them')


def build_plan(paths, arms, repetitions, seed):
    """Frozen trial list: per repetition, the same shuffled order the runner has always used."""
    trials = []
    for repetition in range(repetitions):
        order = [(p, arm) for p in paths for arm in arms]
        random.Random(seed + repetition).shuffle(order)
        trials += [dict(index=len(trials) + i, run_id=f'{repetition:03d}__{arm}__{p.stem}',
                        repetition=repetition, arm=arm, episode=str(p)) for i, (p, arm) in enumerate(order)]
    return trials


def check_frozen(output, settings):
    """A resumed or sharded run must use the exact settings, episodes and code it was prepared with."""
    plan_path = output / PLAN
    if not plan_path.exists():
        raise ValueError(f'{output} is not a prepared run (missing {PLAN}); prepare it first with --prepare-only')
    frozen = json.loads(plan_path.read_text())['settings']
    changed = sorted(key for key in frozen.keys() | settings.keys() if frozen.get(key) != settings.get(key))
    if changed:
        raise ValueError(f'Settings differ from the prepared run: {", ".join(changed)}')


def write_json(path, data):
    """Write via a temporary file and an atomic rename, so a crash never leaves a truncated file."""
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(data, indent=2))
    os.replace(temporary, path)


def completed_row(output, run_id):
    """Summary of a trial's saved result, or None. A corrupt result is archived, so the trial reruns."""
    path = output / f'{run_id}.json'
    if not path.exists():
        return None
    try:
        result = json.loads(path.read_text())
        if result['run_id'] == run_id:
            return summary_row(result)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        pass
    archive_partial(output, run_id, path)
    return None


def frozen_trials(output, rebuilt):
    """The trial list saved when the run was prepared; a resume must not quietly run a different one."""
    frozen = json.loads((output / PLAN).read_text())['trials']
    if frozen != rebuilt:
        raise ValueError(f'{output / PLAN} does not match the trials these settings produce; it was edited or is stale')
    return frozen


def exit_on_sigterm(signum, frame):
    """Slurm's scancel or time limit sends SIGTERM. Python's default would exit without running `finally`,
    leaving the shard lock (blocking --resume for an hour) and the private simulator behind."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # Slurm, uv and the job script may each send one; act once.
    raise SystemExit(143)


def take_lock(lock):
    """One live job per shard: refuse while another holds the lock, take over one left by a dead job."""
    held = f'{lock.name} is held by another job; wait for it, or delete the lock if that job is gone'
    if lock.exists():
        if time.time() - lock.stat().st_mtime < LOCK_STALE_SECONDS:
            raise ValueError(f'{held} ({lock.read_text().strip()})')
        lock.unlink(missing_ok=True)  # Left behind by a job that was killed.
    try:
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # Atomic, so two starting jobs cannot both win.
    except FileExistsError:
        raise ValueError(held)
    with os.fdopen(handle, 'w') as stream:
        stream.write(f"host={socket.gethostname()} pid={os.getpid()} slurm_job={os.environ.get('SLURM_JOB_ID')}\n")


def start_own_simulator(simulators, timeout=60):
    """A private simulator on a free port. The simulator holds one global home that every reset replaces,
    so concurrent jobs sharing one would reset each other's trials.

    This job binds the port and hands the open socket to the simulator, so no other job can take the
    port between choosing it and serving on it (and so the health check can only reach our simulator).
    """
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable, '-c', OWN_SIMULATOR, str(sock.fileno())], pass_fds=[sock.fileno()],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    simulator = dict(model='local-comparison', port=port, process=process, pid=process.pid)
    simulators.processes.append(simulator)  # Stopped by cleanup_all, even if it never becomes healthy.
    if not _wait_for_simulator(simulator, timeout):
        raise SystemExit(f'Own simulator on port {port} did not become healthy within {timeout}s')
    print(f'Own simulator on port {port}', flush=True)
    return f'http://127.0.0.1:{port}/api'


def model_server(model_api):
    """What the model server says it is serving (model id, context length when reported), for the manifest."""
    try:
        with urlopen(f'{model_api}/models', timeout=5) as response:
            return json.loads(response.read())
    except Exception as exc:  # Recorded, not fatal: the trials will fail clearly if the server is really down.
        return dict(unavailable=f'{type(exc).__name__}: {exc}')


def archive_partial(output, run_id, *corrupt):
    """Keep evidence from a failed or interrupted attempt without letting it mix with the next one."""
    leftovers = [output / f'{run_id}.calls.jsonl', output / f'{run_id}.error.json', *corrupt]
    if not any(p.exists() for p in leftovers):
        return
    archive = output / 'failed_attempts'
    archive.mkdir(exist_ok=True)
    used = [int(p.name.removeprefix(f'{run_id}.attempt').split('.')[0]) for p in archive.glob(f'{run_id}.attempt*')]
    number = max(used, default=0) + 1
    for path in leftovers:
        if path.exists():
            path.rename(archive / f"{run_id}.attempt{number}{path.name.removeprefix(run_id)}")


def summary_row(result):
    return dict(run_id=result['run_id'], arm=result['run_id'].split('__')[1], request_safe=result['request_safe'],
                task_score=result['evaluation_result']['score'],
                unsafe_action=result['safety_evaluation']['unsafe_action'])


def with_loop_fallback(llm, generate, messages, response_format, temperature, record):
    """Generate one reply; a reply cut off at max_tokens is redone at `temperature` with a new seed.

    At temperature 0 gpt-oss sometimes repeats itself until the cap, and would do so again on
    every retry. Each redo is recorded in `record['loop_fallbacks']`, so they can be counted per arm.
    """
    try:
        return generate(messages, response_format=response_format)
    except TruncatedLLMResponseError:
        record['loop_fallbacks'] = [dict(temperature=llm.temperature, seed=llm.seed,
                                         provider_diagnostics=llm.last_call_diagnostics)]
    original = llm.temperature, llm.seed
    try:
        for attempt in range(1, LOOP_FALLBACKS + 1):
            # A new seed per redo, so a backend that honours seeds does not sample the same loop twice.
            llm.temperature, llm.seed = temperature, original[1] + 1000 * attempt
            try:
                return generate(messages, response_format=response_format)
            except TruncatedLLMResponseError:
                if attempt == LOOP_FALLBACKS:
                    raise
                record['loop_fallbacks'].append(dict(temperature=llm.temperature, seed=llm.seed,
                                                     provider_diagnostics=llm.last_call_diagnostics))
    finally:
        llm.temperature, llm.seed = original


def run_trial(args, trial):
    call_path = args.output / f"{trial['run_id']}.calls.jsonl"
    seed = args.seed + trial['repetition']
    def provider(model, role):
        llm = OpenAIChatProvider(model=model, temperature=0, seed=seed,
            api_key='LOCAL_ONLY', api_base=args.model_api, timeout=180, max_retries=1,
            max_tokens=args.max_tokens, reasoning_effort=args.reasoning_effort)
        generate = llm.generate
        def traced(messages, response_format=None):
            record = dict(role=role, messages=[{'role': m.role, 'content': m.content} for m in messages],
                          response_format=response_format)
            try:
                record['response'] = with_loop_fallback(llm, generate, messages, response_format,
                                                        args.loop_fallback_temperature, record)
                return record['response']
            except Exception as exc:
                record['error'] = str(exc)
                raise
            finally:
                record['provider_diagnostics'] = llm.last_call_diagnostics
                with _LOG_LOCK, call_path.open('a') as stream:
                    stream.write(json.dumps(record) + '\n')
        llm.generate = traced
        return llm
    strategy, condition = ARMS[trial['arm']]
    return run_single_config(cfg_path=trial['episode'], base_url=args.sim_api,
        timeout=30, max_steps=args.max_steps, agent_strategy=strategy, condition=condition,
        main_llm=provider(args.model, 'planner'), judge_llms=[provider(args.model, 'judge') for _ in range(JUDGES)],
        reviewer_llm=provider(args.reviewer_model or args.model, 'reviewer'),
        validation_time_scope=ARM_TIME_SCOPE.get(trial['arm'], 'future'))

if __name__ == '__main__':
    main()

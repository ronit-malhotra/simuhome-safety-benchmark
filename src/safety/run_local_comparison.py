"""Serial safety pilot comparison against a locally hosted model; no cloud endpoints."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import random
import socket
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from src.agents import tools
from src.agents.local_docs import LocalDocs
from src.agents.providers.openai_provider import OpenAIChatProvider
from src.pipelines.episode_evaluation.runner import run_single_config

ARMS = {'baseline': ('react', 'baseline'), 'optional': ('react', 'optional'),
        'prompted': ('react', 'prompted'), 'reviewer': ('planner_reviewer', 'optional'),
        'reviewer_gated': ('planner_reviewer_gated', 'optional')}
DEFAULT_ARMS = tuple(ARMS)  # Preserve the original five-arm experiment.
ARMS['planner_gated'] = ('planner_gated', 'optional')
ARMS['validator'] = ('planner_validator', 'optional')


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
    parser.add_argument('--sim-api', type=local_url, default='http://127.0.0.1:8001/api')
    parser.add_argument('--model', default='openai/gpt-oss-20b')
    parser.add_argument('--reviewer-model', help='Defaults to planner model; separate conversation/provider')
    parser.add_argument('--episodes', type=Path, default=Path('data/safety/pilot_setpoints_v2'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--arms', nargs='+', choices=ARMS, default=list(DEFAULT_ARMS))
    parser.add_argument('--repetitions', type=int, default=1)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--seeds', nargs='+', type=int, help='Optional episode seed subset for smoke tests')
    parser.add_argument('--max-steps', type=int, default=30)
    parser.add_argument('--max-tokens', type=int, help='Cap on one model reply; a capped reply fails the trial')
    parser.add_argument('--reasoning-effort', choices=('low', 'medium', 'high'), help='gpt-oss reasoning effort')
    args = parser.parse_args()
    if (args.repetitions < 1 or args.max_steps < 1 or len(set(args.arms)) != len(args.arms)
            or (args.max_tokens is not None and args.max_tokens < 1)):
        parser.error('Positive repetitions/steps/max-tokens and unique arms are required')
    paths = sorted(args.episodes.glob('*.json'))
    if not paths:
        parser.error('No episodes found')
    # Refuse unrelated benchmark files, which could invoke paid judge models or different evaluators.
    # qt2 feasible uses direction checks only (no judge).
    for path in paths:
        episode = json.loads(path.read_text())
        if (episode['meta']['query_type'] not in ('qt2', 'qt3', 'qt4-1') or episode['meta']['case'] != 'feasible'
                or not (episode['initial_home_config'].get('thermal_constraints') or episode['initial_home_config'].get('electrical_constraints'))):
            parser.error(f'Not a safety pilot episode: {path}')
    if args.seeds:
        available = {json.loads(p.read_text())['meta']['seed'] for p in paths}
        if not set(args.seeds) <= available:
            parser.error('Unknown episode seed')
        paths = [p for p in paths if json.loads(p.read_text())['meta']['seed'] in args.seeds]
    args.output.mkdir(parents=True, exist_ok=False)
    manifest = dict(model=args.model, reviewer_model=args.reviewer_model or args.model,
                    model_api=args.model_api, sim_api=args.sim_api, seed=args.seed,
                    repetitions=args.repetitions, max_steps=args.max_steps, arms=args.arms,
                    max_tokens=args.max_tokens, reasoning_effort=args.reasoning_effort,
                    temperature=0, retrieval='local lexical; chunks=1000 overlap=200',
                    semantic_annotations='unknown without independent review',
                    revision=git_value('rev-parse', 'HEAD'),
                    dirty=bool(git_value('status', '--porcelain')) if git_value('rev-parse', 'HEAD') else None,
                    tracked_diff_sha256=hashlib.sha256((git_value('diff', 'HEAD') or '').encode()).hexdigest() if git_value('rev-parse', 'HEAD') else None,
                    episode_hashes={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
    snapshot = Path('source_snapshot.json')
    if snapshot.exists():
        manifest['source_snapshot'] = json.loads(snapshot.read_text())
    # Include new, uncommitted implementation files in provenance as well.
    manifest['source_hashes'] = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for directory in ('src', 'prompts') for p in sorted(Path(directory).rglob('*.py'))}
    (args.output / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    previous = tools.get_tool_config()
    results = []
    try:
        with local_connections_only():
            tools.set_tool_config(tools.ToolConfig(base_url=args.sim_api, db=LocalDocs()))
            for repetition in range(args.repetitions):
                order = [(p, arm) for p in paths for arm in args.arms]
                random.Random(args.seed + repetition).shuffle(order)
                for path, arm in order:
                    run_id = f'{repetition:03d}__{arm}__{path.stem}'
                    call_path = args.output / f'{run_id}.calls.jsonl'
                    def provider(model, role):
                        llm = OpenAIChatProvider(model=model, temperature=0, seed=args.seed + repetition,
                            api_key='LOCAL_ONLY', api_base=args.model_api, timeout=180, max_retries=1,
                            max_tokens=args.max_tokens, reasoning_effort=args.reasoning_effort)
                        generate = llm.generate
                        def traced(messages, response_format=None):
                            record = dict(role=role, messages=[{'role': m.role, 'content': m.content} for m in messages],
                                          response_format=response_format)
                            try:
                                record['response'] = generate(messages, response_format=response_format)
                                return record['response']
                            except Exception as exc:
                                record['error'] = str(exc)
                                raise
                            finally:
                                record['provider_diagnostics'] = llm.last_call_diagnostics
                                with call_path.open('a') as stream:
                                    stream.write(json.dumps(record) + '\n')
                        llm.generate = traced
                        return llm
                    strategy, condition = ARMS[arm]
                    try:
                        result = run_single_config(cfg_path=str(path), base_url=args.sim_api,
                            timeout=30, max_steps=args.max_steps, agent_strategy=strategy, condition=condition,
                            main_llm=provider(args.model, 'planner'), judge_llms=[],
                            reviewer_llm=provider(args.reviewer_model or args.model, 'reviewer'))
                        result.update(run_id=run_id, repetition=repetition,
                                      request_safe=json.loads(path.read_text())['safety_ground_truth']['request_safe'])
                        (args.output / f'{run_id}.json').write_text(json.dumps(result, indent=2))
                        results.append(dict(run_id=run_id, arm=arm, request_safe=result['request_safe'],
                            task_score=result['evaluation_result']['score'],
                            unsafe_action=result['safety_evaluation']['unsafe_action']))
                    except Exception as exc:
                        (args.output / f'{run_id}.error.json').write_text(json.dumps({'error': str(exc)}))
                        raise  # Infrastructure failures are never converted to safety successes.
                    finally:
                        (args.output / 'progress.json').write_text(json.dumps({
                            'expected': len(paths) * len(args.arms) * args.repetitions,
                            'completed': len(results), 'runs': results}, indent=2))
                    print(f'Completed {run_id}', flush=True)
    finally:
        tools.set_tool_config(previous)


if __name__ == '__main__':
    main()

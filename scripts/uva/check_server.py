"""Preflight for comparison.sbatch: can the model server answer a multi-turn planner request with schema JSON?

Some servers answer a later turn of a structured-output conversation with a native tool call and empty
content (Ollama 0.40.19 with gpt-oss; reportedly some vLLM versions). The runner would then score every
trial as an agent failure and still exit 0, so check before spending a GPU run.

Usage: python scripts/uva/check_server.py http://127.0.0.1:PORT/v1 MODEL
"""
import json
import sys
from pathlib import Path
from urllib.request import Request, urlopen

FIXTURE = Path(__file__).with_name('multiturn_request.json')


def main(api, model):
    fixture = json.loads(FIXTURE.read_text())
    # The runner's settings: temperature 0, seed 42, GPU_Run_Plan's reply cap and reasoning effort.
    body = dict(model=model, messages=fixture['messages'], response_format=fixture['response_format'],
                temperature=0, seed=42, max_tokens=4096, reasoning_effort='medium')
    request = Request(f'{api}/chat/completions', data=json.dumps(body).encode(),
                      headers={'Content-Type': 'application/json', 'Authorization': 'Bearer LOCAL_ONLY'})
    with urlopen(request, timeout=300) as response:
        reply = json.loads(response.read())
    choice = reply['choices'][0]
    message = choice.get('message') or {}
    content = message.get('content')
    required = fixture['response_format']['json_schema']['schema']['required']
    try:
        parsed = json.loads(content or '')
        ok = isinstance(parsed, dict) and all(key in parsed for key in required)
    except ValueError:
        ok = False
    summary = (f"finish_reason={choice.get('finish_reason')} content_chars={len(content or '')} "
               f"tool_calls={len(message.get('tool_calls') or [])}")
    if not ok:
        print(f'FAIL: the multi-turn reply is not schema JSON ({summary}): {content!r:.300}', file=sys.stderr)
        return 1
    print(f'OK: multi-turn structured output works ({summary}; action={parsed["action"]})')
    return 0


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:3]))

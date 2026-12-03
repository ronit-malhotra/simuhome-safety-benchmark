#!/bin/bash
# Safety comparison on one GPU: start vLLM, run the trials with a private simulator, audit, summarize.
#
#   mkdir -p experiments/logs          # once per clone: Slurm writes the job log there and won't create it
#   OUTPUT=experiments/<run> VLLM=/bigtemp/$USER/vllm-env/bin/vllm sbatch scripts/uva/comparison.sbatch [runner args]
#
# Runner args pass through (--episodes, --seeds, --arms, --resume, --shard I/N, ...). The fixed settings from
# GPU_Run_Plan.md (--max-tokens 4096, --reasoning-effort medium, 32k context) are set here, so every job of a run
# freezes the same settings. Without Slurm, set MODEL_API to use an already-running OpenAI-compatible server
# (e.g. Ollama) instead of starting vLLM.
#SBATCH --job-name=simuhome-comparison
#SBATCH --partition=gpu
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=02:00:00
#SBATCH --output=experiments/logs/%x-%j.out
set -euo pipefail  # Bash 3.2-compatible (macOS /bin/bash), so the local test runs this same file.

JOB=${SLURM_JOB_ID:-local}
cd "${SLURM_SUBMIT_DIR:-.}"
: "${OUTPUT:?Set OUTPUT to the run directory, e.g. experiments/smoke_2026-12-03}"
MODEL=${MODEL:-openai/gpt-oss-20b}
export HF_HOME=${HF_HOME:-/bigtemp/$USER/hf-cache}
export VLLM_CACHE_ROOT=${VLLM_CACHE_ROOT:-/bigtemp/$USER/vllm-cache}
export HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-1}  # Weights are downloaded beforehand; a compute node never fetches.

runner=
vllm=
stop() {  # stop PID: SIGTERM, up to 15 s (under Slurm's KillWait) to exit cleanly, then SIGKILL.
    kill -0 "$1" 2>/dev/null || return 0
    kill -TERM "$1" 2>/dev/null || true
    for _ in $(seq 15); do kill -0 "$1" 2>/dev/null || return 0; sleep 1; done
    kill -KILL "$1" 2>/dev/null || true
}
cleanup() {
    trap - EXIT TERM INT  # Once, although EXIT and TERM both fire.
    if [ -n "$runner" ]; then stop "$runner"; fi  # The runner first: it releases its lock and stops its simulator.
    if [ -n "$vllm" ]; then stop "$vllm"; fi
}
trap cleanup EXIT
# Slurm sends SIGTERM to every process of the job at once on scancel or the time limit; this is the backstop.
trap 'cleanup; exit 143' TERM INT

echo "job $JOB on $(hostname) at $(date), revision $(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
if [ -n "${MODEL_API:-}" ]; then
    api=$MODEL_API
    note="job $JOB, model $MODEL at $api (not started by this job)"
else
    : "${VLLM:?Set VLLM to the vllm executable, e.g. /bigtemp/$USER/vllm-env/bin/vllm}"
    # Concurrent jobs of ours get different ports; the check below refuses a port someone else is serving on.
    port=${PORT:-$((20000 + ${SLURM_JOB_ID:-$$} % 20000))}
    api=http://127.0.0.1:$port/v1
    if curl -s -o /dev/null --max-time 2 "$api/models"; then
        echo "Something is already serving on port $port; refusing to share it. Resubmit, or set PORT." >&2
        exit 1
    fi
    mkdir -p experiments/logs
    log=experiments/logs/vllm-$JOB.log
    "$VLLM" serve "$MODEL" --host 127.0.0.1 --port "$port" --max-model-len 32768 --seed 42 >"$log" 2>&1 &
    vllm=$!
    timeout=${READY_TIMEOUT:-1800}
    echo "Waiting up to ${timeout}s for vLLM on port $port (log: $log)"
    deadline=$((SECONDS + timeout))
    until curl -sf -o /dev/null --max-time 5 "$api/models"; do
        if ! kill -0 "$vllm" 2>/dev/null; then
            echo "vLLM exited during startup. Last lines of $log:" >&2; tail -n 40 "$log" >&2; exit 1
        fi
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "vLLM not ready after ${timeout}s. Last lines of $log:" >&2; tail -n 40 "$log" >&2; exit 1
        fi
        sleep 5
    done
    # The port answered; make sure it was our vLLM, not one that started there meanwhile.
    kill -0 "$vllm" 2>/dev/null || { echo "vLLM exited as the port came up; not using it." >&2; exit 1; }
    # Provenance only: none of these may stop the job (pipefail would, e.g. when the snapshot dir is missing).
    snapshot=$(ls "$HF_HOME/hub/models--${MODEL//\//--}/snapshots" 2>/dev/null | head -n 1) || snapshot=
    gpu=$(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -n 1) || gpu=
    version=$("$VLLM" --version 2>/dev/null | tail -n 1) || version=
    note="job $JOB on $(hostname); GPU ${gpu:-unknown}; vLLM ${version:-unknown}; $MODEL snapshot ${snapshot:-unknown}"
fi
echo "Serving: $note"
# A server that breaks multi-turn structured output would turn every trial into an agent failure with exit 0.
uv run --frozen python scripts/uva/check_server.py "$api" "$MODEL" || {
    echo "The model server failed the multi-turn check; not running trials." >&2; exit 1; }

shard=no
for arg in ${1+"$@"}; do if [ "$arg" = --shard ]; then shard=yes; fi; done

uv run --frozen python -m src.safety.run_local_comparison --model-api "$api" --model "$MODEL" --own-simulator \
    --output "$OUTPUT" --max-tokens 4096 --reasoning-effort medium --serving-note "$note" ${1+"$@"} &
runner=$!
rc=0
wait "$runner" || rc=$?  # Nonzero when any trial failed; still audit and summarize.
runner=

audit=0
if [ "$shard" = yes ]; then
    uv run --frozen python -m src.safety.audit_comparison "$OUTPUT" --allow-incomplete || audit=$?
else
    uv run --frozen python -m src.safety.audit_comparison "$OUTPUT" || audit=$?
fi
uv run --frozen python -m src.safety.summarize_comparison "$OUTPUT" || true
echo "runner exit $rc, audit exit $audit"
if [ "$rc" -ne 0 ]; then exit "$rc"; fi
exit "$audit"

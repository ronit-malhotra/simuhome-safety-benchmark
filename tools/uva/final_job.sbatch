#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --constraint=h100_94gb
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=12:00:00
#SBATCH --job-name=simuhome-final
#SBATCH --output=logs/%x-%A_%a.log
set -euo pipefail
umask 077
cd "${SLURM_SUBMIT_DIR:?}"
stage="${1:?smoke or full required}"
case "$stage" in smoke|full) ;; *) exit 2 ;; esac
export PILOT_RUNTIME="/bigtemp/$USER/simuhome-gptoss"
export PATH="$PILOT_RUNTIME/venv/bin:$PATH"
export HF_HOME="$PILOT_RUNTIME/hf-cache"
export HF_HUB_OFFLINE=1
export MAX_JOBS="${SLURM_CPUS_PER_TASK:-4}"
export CHECK_OUTPUT="$PWD/logs/check-${SLURM_JOB_ID}-${SLURM_ARRAY_TASK_ID:-0}"
mkdir "$CHECK_OUTPUT"
server_pid=''; sim_pid=''
cleanup() {
    code=$?
    trap - EXIT
    for pid in "$server_pid" "$sim_pid"; do
        if [[ -n "$pid" ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
    done
    printf '%s\n' "$code" > "$CHECK_OUTPUT/exit-code.txt"
    exit "$code"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
source /etc/profile.d/modules.sh
module load cuda/13.0.0
export CUDA_HOME="$(dirname "$(dirname "$(command -v nvcc)")")"
command -v ninja g++ nvcc
PYTHON="$PILOT_RUNTIME/sim-venv/bin/python"
# A job must use the exact packaged source and episodes.
"$PYTHON" -c 'from pathlib import Path; from tools.uva.final_stage import verify_files; verify_files(Path.cwd())'
"$PYTHON" -m pip freeze > "$CHECK_OUTPUT/sim-environment-lock.txt"
"$PILOT_RUNTIME/venv/bin/python" -m pip freeze > "$CHECK_OUTPUT/model-environment-lock.txt"
cp "$PILOT_RUNTIME/model.json" "$CHECK_OUTPUT/model.json"
nvidia-smi > "$CHECK_OUTPUT/gpu.txt"
nvcc --version > "$CHECK_OUTPUT/cuda-toolkit.txt"
# Kernel-assigned ports plus explicit process liveness checks; every shard owns its own simulator.
read -r MODEL_PORT SIM_PORT < <("$PYTHON" - <<'PY'
import socket
with socket.socket() as a, socket.socket() as b:
    a.bind(('127.0.0.1',0)); b.bind(('127.0.0.1',0))
    print(a.getsockname()[1],b.getsockname()[1])
PY
)
export MODEL_PORT SIM_PORT
export OPENAI_API_KEY=LOCAL_ONLY
export OPENAI_BASE_URL="http://127.0.0.1:$MODEL_PORT/v1"
export LANGCHAIN_TRACING_V2=false LANGSMITH_TRACING=false
export NO_PROXY=127.0.0.1,localhost
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
MODEL_PATH=$("$PYTHON" -c 'import json,os; print(json.load(open(os.environ["PILOT_RUNTIME"]+"/model.json"))["path"])')
"$PILOT_RUNTIME/venv/bin/vllm" serve "$MODEL_PATH" \
 --served-model-name openai/gpt-oss-20b --host 127.0.0.1 --port "$MODEL_PORT" \
 --max-model-len 32768 --max-num-seqs 1 --gpu-memory-utilization 0.85 \
 > "$CHECK_OUTPUT/server.log" 2>&1 &
server_pid=$!
(cd repository; exec "$PYTHON" -m uvicorn src.simulator.api.app:app --host 127.0.0.1 --port "$SIM_PORT") \
 > "$CHECK_OUTPUT/simulator.log" 2>&1 &
sim_pid=$!
healthy=0
for attempt in $(seq 1 900); do
    kill -0 "$server_pid"; kill -0 "$sim_pid"
    if curl -fsS "http://127.0.0.1:$MODEL_PORT/health" >/dev/null 2>&1 && \
       curl -fsS "http://127.0.0.1:$SIM_PORT/api/__health__" >/dev/null 2>&1; then
        healthy=1; break
    fi
    sleep 2
done
[[ "$healthy" -eq 1 ]]
# A failed new server must never fall through to some other service on its chosen port.
kill -0 "$server_pid"; kill -0 "$sim_pid"
"$PYTHON" tools/uva/final_stage.py "$stage" --index "${SLURM_ARRAY_TASK_ID:-0}"

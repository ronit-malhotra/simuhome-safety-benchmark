#!/bin/bash
# Run once from the uploaded, checksum-verified package root. No submissions during preparation.
set -euo pipefail
umask 077
[[ -f final_plan.json && -f file_hashes.json ]]
mkdir -p logs results
# Persistent marker prevents a second invocation from submitting duplicate work.
mkdir submission.lock || { echo 'Submission already attempted; inspect jobs before taking further action.' >&2; exit 1; }
python="/bigtemp/$USER/simuhome-gptoss/sim-venv/bin/python"
"$python" -c 'from pathlib import Path; from tools.uva.final_stage import verify_files; verify_files(Path.cwd())'
shards=$("$python" -c 'import json; print(json.load(open("final_plan.json"))["shards"])')
smoke=$(sbatch --parsable --time=02:00:00 --job-name=simuhome-final-smoke tools/uva/final_job.sbatch smoke)
smoke="${smoke%%;*}"
printf '%s\n' "$smoke" > logs/smoke-job-id.txt
# Completion requires strict smoke audit, successful safe tasks, and no unsafe/unknown gated executions.
full=$(sbatch --parsable --dependency="afterok:$smoke" --kill-on-invalid-dep=yes \
 --array="0-$((shards-1))%$shards" tools/uva/final_job.sbatch full)
full="${full%%;*}"
printf '%s\n' "$full" > logs/full-job-id.txt
printf 'Smoke job: %s\nDependent full array: %s (%s shards)\n' "$smoke" "$full" "$shards"

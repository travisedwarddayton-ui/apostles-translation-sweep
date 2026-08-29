#!/usr/bin/env bash
# One sweep batch: run the single-work worker repeatedly for up to BUDGET
# seconds (default 40 min). Stops early on SWEEP_COMPLETE, skip-budget, or a
# worker failure. Ledger (ledger.jsonl) makes every run resumable.
cd /mnt/projects/dev/apostles-translation-sweep || exit 1
BUDGET=${1:-2400}
end=$((SECONDS + BUDGET))
n=0
while [ $SECONDS -lt $end ]; do
  out=$(python3 -u translate_work.py 2>&1) || { echo "$out"; echo "WORKER_FAILED"; exit 1; }
  echo "$out" | tee -a sweep.log
  n=$((n + 1))
  case "$out" in
    *SWEEP_COMPLETE*) echo "BATCH_DONE works=$n (sweep complete)"; exit 0;;
    *"skip budget reached"*) echo "BATCH_DONE works=$n (skip budget)"; exit 0;;
  esac
done
echo "BATCH_DONE works=$n (time budget)"

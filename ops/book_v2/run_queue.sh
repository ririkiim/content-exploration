#!/bin/zsh
# Run book v2 topic extraction over batch CSVs in order; on the GPT limit (exit 3) wait until it clears and resume.
# Usage (repo root): ops/book_v2/run_queue.sh OUT_DIR batch1.csv [batch2.csv ...]
cd "$(dirname "$0")/../.." || exit 1
OUT=$1; shift
for CSV in "$@"; do
  while true; do
    echo "=== $(date '+%m-%d %H:%M') $CSV ==="
    .venv/bin/python -m enrichment.book_v2.run --ids-csv "$CSV" --out "$OUT" --workers 3 --timeout 300
    code=$?
    [ $code -ne 3 ] && break
    echo "$(date '+%m-%d %H:%M') GPT limit reached, probing every 3 minutes"
    until .venv/bin/python -m ops.book_v2.probe_gpt; do sleep 180; done
  done
  [ $code -ne 0 ] && echo "$CSV exit code $code"
done
echo "=== $(date '+%m-%d %H:%M') done ==="

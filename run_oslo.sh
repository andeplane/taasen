#!/bin/bash
# Collects all of Oslo in one go: a trial, a check against the known dates, every street,
# then building types. Stop it with Ctrl-C and start it again as you like: it goes on where it was.
#   bash run_oslo.sh [houses.json]
set -o pipefail
cd "$(dirname "$0")" || exit 1
houses="${1:-houses.json}"
mkdir -p oslo
log=oslo/run.log
run() { echo "== $(date '+%F %T') $*" | tee -a "$log"; PYTHONUNBUFFERED=1 "$@" 2>&1 | tee -a "$log"; }
fail() { echo "== STOPPED: $1" | tee -a "$log"; exit 1; }
# Keep a Mac awake while this runs.
command -v caffeinate >/dev/null && caffeinate -i -w $$ &

if [ ! -f oslo/trial_ok ]; then
  run python3 collect_oslo.py --postcodes 0880,0875 --limit 20 || fail "the trial did not finish"
  run python3 check_trial.py oslo/oslo_transfers.json "$houses" || fail "the trial does not match the known dates"
  touch oslo/trial_ok
fi
run python3 collect_oslo.py || fail "not every street is in; run this again to go on"
echo "== TRANSFERS DONE" | tee -a "$log"
run python3 collect_oslo.py --types || fail "building types are not complete; run this again to go on"
echo "== ALL DONE" | tee -a "$log"

#!/usr/bin/env bash
# TMC campaign, run 4: protection cost (F). Runs ON ax-1, detached:
#   cd ~/radp && (setsid nohup bash experiments/campaign_20261204.sh \
#       > experiments/results/tmc1204/campaign.log 2>&1 < /dev/null &)
# Rerunning resumes from the per-cell checkpoint.
#
# Same fleet config as runs 1-3 (spread R, max_backups_per_host 1,
# jetson_clocks pinned, Nano desktops off). Code: the commit preflight checks
# out clean; rows carry "code_version".
#
# F: protection off / single parity / double parity / replication, 20 rounds,
# per-round shuffled order, 10 x 20-token requests per cell after a discarded
# primer. Statistic: paired change vs the same round's protection-off cell
# with a t-based 95% CI (experiments/b1_steady_7b.py). ~7.5 h.
# The driver restores worker KV-ship off / surgical / k=1 at the end.
set -u
cd "$(dirname "$0")/.."
export ANSIBLE_CONFIG="$PWD/deploy/ansible.cfg"
export ANSIBLE_HOST_KEY_CHECKING=False
PY=.venv/bin/python
ANS=".venv/bin/ansible"
INV=deploy/inventory.ini
OUT=experiments/results/tmc1204
mkdir -p "$OUT/resources"
STATUS="$OUT/STATUS.txt"
note() { echo "$(date '+%F %T %Z')  $*" | tee -a "$STATUS"; }

# ---------------------------------------------------------------- preflight
preflight() {
  local ok=1
  if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
    note "PREFLIGHT FAIL uncommitted changes in the checkout"; ok=0
  fi
  for h in on-1 on-2 on-5 on-6 ao-1 ao-2; do
    local s
    s=$($ANS "$h" -i $INV -m shell \
          -a 'echo "$(systemctl is-active radp-worker) $(systemctl is-active jetson-clocks)"' \
          2>/dev/null | tail -1)
    if [[ "$s" != "active active" ]]; then
      note "PREFLIGHT FAIL $h: worker/clocks = '$s'"; ok=0
    fi
  done
  [[ "$(systemctl is-active radp-coordinator)" == "active" ]] || { note "PREFLIGHT FAIL coordinator"; ok=0; }
  grep -q "max_backups_per_host: 1" /etc/radp/cluster.yaml || { note "PREFLIGHT FAIL cap"; ok=0; }
  $ANS workers -i $INV -m file -a "path=/tmp/radp_fault.json state=absent" >/dev/null 2>&1
  return $(( ok ? 0 : 1 ))
}

# ---------------------------------------------------------------- sampler
sampler_start() {
  rm -f /tmp/radp_sampler.stop
  $ANS workers -i $INV -m copy \
      -a "src=experiments/resource_sampler.sh dest=/tmp/radp_resource_sampler.sh mode=0755" >/dev/null 2>&1
  $ANS workers -i $INV -m shell -a 'rm -f /tmp/radp_sampler.stop /var/tmp/radp_res.csv; setsid nohup bash /tmp/radp_resource_sampler.sh radp-worker /var/tmp/radp_res.csv 1 16 >/dev/null 2>&1 < /dev/null &' >/dev/null 2>&1
  (setsid nohup bash experiments/resource_sampler.sh radp-coordinator "$OUT/resources/ax-1.csv" 1 16 >/dev/null 2>&1 < /dev/null &)
  note "sampler started (1 s, all workers + coordinator)"
}
sampler_stop() {
  touch /tmp/radp_sampler.stop
  $ANS workers -i $INV -m file -a "path=/tmp/radp_sampler.stop state=touch" >/dev/null 2>&1
  sleep 3
  for h in on-1 on-2 on-5 on-6 ao-1 ao-2; do
    $ANS "$h" -i $INV -m fetch -a "src=/var/tmp/radp_res.csv dest=$OUT/resources/$h.csv flat=yes" >/dev/null 2>&1
  done
  note "sampler stopped, CSVs in $OUT/resources/: $(ls "$OUT/resources" | tr '\n' ' ')"
}

note "=== campaign_20261204 start (host $(hostname), commit $(git rev-parse --short HEAD))"
preflight || { note "ABORT: preflight failed, nothing run"; exit 1; }
note "preflight ok"
if [[ -f "$OUT/steady_summary.json" ]]; then
  note "SKIP  F_steady (already finished)"; exit 0
fi
sampler_start
trap sampler_stop EXIT

note "START F_steady"
"$PY" -m experiments.b1_steady_7b --rounds 20 --requests 10 --max-tokens 20 \
    --prompt "The quick brown fox" --shuffle-seed 1401 \
    --out-dir tmc1204 --checkpoint "$OUT/F_steady.jsonl"
rc=$?
n_all=$(grep -c . "$OUT/F_steady.jsonl" 2>/dev/null); n_all=${n_all:-0}
n_valid=$(grep -c '"valid": true' "$OUT/F_steady.jsonl" 2>/dev/null); n_valid=${n_valid:-0}
note "END   F_steady rc=$rc cells=$n_all valid=$n_valid (80 expected)"
note "=== campaign_20261204 done"

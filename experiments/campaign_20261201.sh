#!/usr/bin/env bash
# TMC campaign, night 1 (2026-12-01). Runs ON ax-1, detached:
#   cd ~/radp && setsid nohup bash experiments/campaign_20261201.sh \
#       > experiments/results/tmc1201/campaign.log 2>&1 < /dev/null &
# Rerunning the same command resumes: every block keeps a per-trial
# checkpoint (JSONL) and skips trials already recorded.
#
# Fleet config this assumes (deployed 2026-12-01, f4248b6 + spread R):
#   placement on-6 L1-6, on-2 L7-10, on-1 L11-14, on-5 L15-18, ao-2 L19-25, ao-1 L26-32
#   R on-6->on-5, on-2->on-1, on-1->ao-2, on-5->on-2, ao-2->ao-1, ao-1->on-6
#   max_backups_per_host 1, jetson_clocks pinned, Nano desktops off.
#
# Order: preflight -> P (pilot: real double failures, 3 pairs at P=8)
#        -> A (single failure, 4 modes x 5 positions x 5 repeats, victim on-2)
#        -> C (k=2 real double failure on-2+ao-2 x 5 positions x 5 repeats),
#           only if the P trial for on-2+ao-2 was valid.
set -u
cd "$(dirname "$0")/.."
# ax-1 runs ansible from ~/radp, where deploy/ansible.cfg is not picked up by
# default; it also has no known_hosts entries for the fleet's new IPs.
export ANSIBLE_CONFIG="$PWD/deploy/ansible.cfg"
export ANSIBLE_HOST_KEY_CHECKING=False
PY=.venv/bin/python
OUT=experiments/results/tmc1201
mkdir -p "$OUT"
STATUS="$OUT/STATUS.txt"
note() { echo "$(date '+%F %T %Z')  $*" | tee -a "$STATUS"; }

COMMON=(--max-tokens 36 --prompt "The quick brown fox")

# ---------------------------------------------------------------- preflight
preflight() {
  local ok=1
  for h in on-1 on-2 on-5 on-6 ao-1 ao-2; do
    local s
    s=$(.venv/bin/ansible "$h" -i deploy/inventory.ini -m shell \
          -a 'echo "$(systemctl is-active radp-worker) $(systemctl is-active jetson-clocks)"' \
          2>/dev/null | tail -1)
    if [[ "$s" != "active active" ]]; then
      note "PREFLIGHT FAIL $h: worker/clocks = '$s'"; ok=0
    fi
  done
  if [[ "$(systemctl is-active radp-coordinator)" != "active" ]]; then
    note "PREFLIGHT FAIL coordinator not active"; ok=0
  fi
  if ! grep -q "max_backups_per_host: 1" /etc/radp/cluster.yaml; then
    note "PREFLIGHT FAIL cluster.yaml lacks max_backups_per_host: 1"; ok=0
  fi
  .venv/bin/ansible workers -i deploy/inventory.ini -m file \
      -a "path=/tmp/radp_fault.json state=absent" >/dev/null 2>&1
  return $(( ok ? 0 : 1 ))
}

run_block() {  # name, then driver args
  local name=$1; shift
  if [[ -f "$OUT/$name.json" ]]; then  # written only when a block finishes
    note "SKIP  $name (already finished)"
    return 0
  fi
  note "START $name"
  "$PY" -m experiments.b1_ft_fleet "$@" "${COMMON[@]}" \
      --out "tmc1201/$name" --checkpoint "$OUT/$name.jsonl"
  local rc=$?
  local n_all n_valid
  n_all=$(grep -c . "$OUT/$name.jsonl" 2>/dev/null); n_all=${n_all:-0}
  n_valid=$(grep -c '"valid": true' "$OUT/$name.jsonl" 2>/dev/null); n_valid=${n_valid:-0}
  note "END   $name rc=$rc trials=$n_all valid=$n_valid"
  return $rc
}

note "=== campaign_20261201 start (host $(hostname), commit $(git rev-parse --short HEAD))"
if ! preflight; then
  note "ABORT: preflight failed, nothing run"
  exit 1
fi
note "preflight ok"

# ---------------------------------------------------------------- P: pilots
# Upstream victim raises at P=8, downstream one exits after P=7; nothing
# pre-marked. Pairs: measured pair, tail pair, victim-is-backup pair.
run_block P_on2_ao2 --modes raid6 --second-failure exit --raid6-victims on-2,ao-2 \
    --positions 8 --repeats 1
run_block P_on2_ao1 --modes raid6 --second-failure exit --raid6-victims on-2,ao-1 \
    --positions 8 --repeats 1
run_block P_on2_on1 --modes raid6 --second-failure exit --raid6-victims on-2,on-1 \
    --positions 8 --repeats 1

# ---------------------------------------------------------------- A
run_block A_single_on2 --modes full_replay,surgical,replicate,parity \
    --victim-host on-2 --victim-start 7 --victim-end 10 \
    --positions 4,8,16,24,32 --repeats 5 --shuffle-seed 1201

# ---------------------------------------------------------------- C (gated)
if grep -q '"valid": true' "$OUT/P_on2_ao2.jsonl" 2>/dev/null; then
  run_block C_raid6_exit_on2_ao2 --modes raid6 --second-failure exit \
      --raid6-victims on-2,ao-2 --positions 4,8,16,24,32 --repeats 5 --shuffle-seed 1202
else
  note "SKIP C: pilot P_on2_ao2 was not valid (see its JSONL)"
fi

note "=== campaign_20261201 done"

#!/usr/bin/env bash
# TMC campaign, run 3 (2026-12-01). Runs ON ax-1, detached:
#   cd ~/radp && (setsid nohup bash experiments/campaign_20261203.sh \
#       > experiments/results/tmc1203/campaign.log 2>&1 < /dev/null &)
# Rerunning resumes: finished blocks are skipped, unfinished ones continue
# from their per-trial JSONL checkpoint.
#
# Same fleet config as runs 1-2 (spread R, max_backups_per_host 1,
# jetson_clocks pinned, Nano desktops off) but NEW recovery code: KV-CARE
# k=1 and k=2 reconstruct by streaming XOR / P+Q folds. Every KV-CARE number
# comes from this run; tmc1201/tmc1202 KV-CARE rows (parity, raid6) are
# superseded. Rows carry "code_version" (driver stamps the commit).
#
# Blocks:
#   A_k1      KV-CARE k=1, victim on-2, P in {4..32}, 5 repeats
#   E7_k1_*   KV-CARE k=1, P in {128, 512, 1024}, 3 repeats
#   E7_fill   Petals + Mod. DejaVu at P=1024, 1 repeat (run 2 lost repeat 2)
#   C         k=2 real double failure (exit) on-2+ao-2, P in {4..32}, 5 repeats
#   B         victim on-5 (L15-18), Recompute/Petals/k=1, P in {4..32}, 3 repeats
#   C+        k=2 exit, the 5 other surviving-backup pairs, P in {8, 32}, 3 repeats
# A resource sampler (experiments/resource_sampler.sh) runs on every node for
# the whole campaign (R1-5, R3-4, R3-8); CSVs land in $OUT/resources/.
set -u
cd "$(dirname "$0")/.."
export ANSIBLE_CONFIG="$PWD/deploy/ansible.cfg"
export ANSIBLE_HOST_KEY_CHECKING=False
PY=.venv/bin/python
ANS=".venv/bin/ansible"
INV=deploy/inventory.ini
OUT=experiments/results/tmc1203
mkdir -p "$OUT/resources"
STATUS="$OUT/STATUS.txt"
note() { echo "$(date '+%F %T %Z')  $*" | tee -a "$STATUS"; }
PROMPT="The quick brown fox"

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

run_block() {  # name max_tokens, then driver args
  local name=$1 maxtok=$2; shift 2
  if [[ -f "$OUT/$name.json" ]]; then
    note "SKIP  $name (already finished)"; return 0
  fi
  note "START $name"
  "$PY" -m experiments.b1_ft_fleet "$@" --max-tokens "$maxtok" --prompt "$PROMPT" \
      --out "tmc1203/$name" --checkpoint "$OUT/$name.jsonl"
  local rc=$?
  local n_all n_valid
  n_all=$(grep -c . "$OUT/$name.jsonl" 2>/dev/null); n_all=${n_all:-0}
  n_valid=$(grep -c '"valid": true' "$OUT/$name.jsonl" 2>/dev/null); n_valid=${n_valid:-0}
  note "END   $name rc=$rc trials=$n_all valid=$n_valid"
}

note "=== campaign_20261203 start (host $(hostname), commit $(git rev-parse --short HEAD))"
preflight || { note "ABORT: preflight failed, nothing run"; exit 1; }
note "preflight ok"
sampler_start
trap sampler_stop EXIT

V_ON2=(--victim-host on-2 --victim-start 7 --victim-end 10)

# ---------------------------------------------------------------- KV-CARE (new code)
run_block A_k1 36 --modes parity "${V_ON2[@]}" \
    --positions 4,8,16,24,32 --repeats 5 --shuffle-seed 1301
run_block E7_k1_P128 132 --modes parity "${V_ON2[@]}" --positions 128 --repeats 3
run_block E7_k1_P512 516 --modes parity "${V_ON2[@]}" --positions 512 --repeats 3
run_block E7_k1_P1024 1028 --modes parity "${V_ON2[@]}" --positions 1024 --repeats 3
run_block E7_fill_P1024 1028 --modes surgical,replicate "${V_ON2[@]}" \
    --positions 1024 --repeats 1 --shuffle-seed 1302
run_block C_k2_on2_ao2 36 --modes raid6 --second-failure exit --raid6-victims on-2,ao-2 \
    --positions 4,8,16,24,32 --repeats 5 --shuffle-seed 1303

# ---------------------------------------------------------------- B
run_block B_single_on5 36 --modes full_replay,surgical,parity \
    --victim-host on-5 --victim-start 15 --victim-end 18 \
    --positions 4,8,16,24,32 --repeats 3 --shuffle-seed 1304

# ---------------------------------------------------------------- C+
for pair in on-2,ao-1 on-1,on-5 on-1,ao-1 on-5,ao-2 on-5,ao-1; do
  run_block "Cplus_${pair/,/_}" 36 --modes raid6 --second-failure exit \
      --raid6-victims "$pair" --positions 8,32 --repeats 3 --shuffle-seed 1305
done

note "=== campaign_20261203 done"

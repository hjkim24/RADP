#!/usr/bin/env bash
# TMC campaign, run 5: E5 (auto re-profile + fresh solve) and Reconfigure (R).
# Runs ON ax-1, detached; the argument names the results directory:
#   cd ~/radp && T=tmc1228 && mkdir -p experiments/results/$T && \
#     (setsid nohup bash experiments/campaign_20261205.sh $T \
#       > experiments/results/$T/campaign.log 2>&1 < /dev/null &)
# Rerunning with the same name resumes: finished blocks are skipped and the
# config saved there is re-installed. A re-measurement needs a NEW name.
#
# Same fleet as runs 1-4 (jetson_clocks pinned, Nano desktops off). The
# placement cache is disabled for the whole run (RADP_PLACEMENT_CACHE=""),
# so every solve, including each Reconfigure re-solve, is fresh.
#
#   E5       auto mode (backup_placement true, cap 1) x 2 boots: re-profile
#            the 6 workers and solve; keep /tmp/radp_scheduler_stats.json
#            (per-phase wall time, measured layer profiles, placement + R).
#   R_pilot  Reconfigure, P=8 x 1, on the canonical manual placement with
#            R={} (backup_placement false). R_main runs only if it is valid.
#   R_main   Reconfigure, P in {4,8,16,24,32} x 2, shuffled.
# On exit (normal or not) the saved spread-R manual config is restored,
# the cache drop-in removed, workers + coordinator restarted.
set -u
cd "$(dirname "$0")/.."
export ANSIBLE_CONFIG="$PWD/deploy/ansible.cfg"
export ANSIBLE_HOST_KEY_CHECKING=False
PY=.venv/bin/python
ANS=".venv/bin/ansible"
INV=deploy/inventory.ini
TAG=${1:?usage: campaign_20261205.sh <results dir name, e.g. tmc1228>}
OUT=experiments/results/$TAG
CFG=/etc/radp/cluster.yaml
DROPIN=/etc/systemd/system/radp-coordinator.service.d/placement_cache.conf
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
  # Clocks are checked on the live sysfs values, not the jetson-clocks unit:
  # the unit stays "active (exited)" after something unpins the clocks, and a
  # low nvpmodel mode (15W) pins them below the hardware max. The memory clock
  # (EMC, root-only) is separate: on-2 kept the 15W cap (2133 MHz) after a live
  # switch to MAXN_SUPER, which slowed its layers 40% through all of tmc1205.
  # Fan/temperature: ao-1's fan died (rpm 0 at pwm 215+, 75 C idle, 2026-12-27);
  # healthy boards idle at 45-55 C.
  for h in on-1 on-2 on-5 on-6 ao-1 ao-2; do
    local s
    s=$($ANS "$h" -i $INV -b -m shell \
          -a 'c=/sys/devices/system/cpu/cpu0/cpufreq; g=$(ls -d /sys/class/devfreq/*gpu* | head -1);
              gtop=$(tr " " "\n" < $g/available_frequencies | sort -n | tail -1);
              p=pinned;
              [ "$(cat $c/scaling_min_freq)" = "$(cat $c/cpuinfo_max_freq)" ] || p="cpu_unpinned($(cat $c/scaling_min_freq)/$(cat $c/cpuinfo_max_freq))";
              [ "$(cat $g/min_freq)" = "$gtop" ] && [ "$(cat $g/max_freq)" = "$gtop" ] || p="$p gpu_unpinned($(cat $g/min_freq)/$(cat $g/max_freq)/$gtop)";
              e=/sys/kernel/debug/bpmp/debug/clk/emc;
              [ "$(cat $e/rate)" = "$(cat $e/max_rate)" ] || p="$p emc_below_max($(cat $e/rate)/$(cat $e/max_rate))";
              rpm=$(cat /sys/class/hwmon/hwmon*/rpm); pwm=$(cat /sys/class/hwmon/hwmon*/pwm1);
              [ "${rpm:-0}" -gt 0 ] || [ "$pwm" = 0 ] || p="$p fan_stopped(pwm=$pwm)";
              tj=$(for z in /sys/class/thermal/thermal_zone*; do grep -q "^tj" $z/type && cat $z/temp; done | sort -n | tail -1);
              [ "${tj:-999999}" -lt 65000 ] || p="$p hot_at_idle(tj=${tj:-unreadable})";
              echo "$(systemctl is-active radp-worker) $p"' \
          2>/dev/null | tail -1)
    if [[ "$s" != "active pinned" ]]; then
      note "PREFLIGHT FAIL $h: worker/clocks/fan = '$s'"; ok=0
    fi
  done
  [[ "$(systemctl is-active radp-coordinator)" == "active" ]] || { note "PREFLIGHT FAIL coordinator"; ok=0; }
  grep -q "max_backups_per_host: 1" $CFG || { note "PREFLIGHT FAIL cap"; ok=0; }
  grep -Eq "heartbeat_timeout_seconds: 5(\.0)?$" $CFG || { note "PREFLIGHT FAIL heartbeat timeout is not 5 s (the paper's value)"; ok=0; }
  grep -q "schedule_mode: manual" $CFG || { note "PREFLIGHT FAIL not the manual spread-R config"; ok=0; }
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
  note "sampler stopped"
}

# ---------------------------------------------------------------- fleet control
install_cfg() {  # local yaml -> /etc/radp/cluster.yaml
  $ANS ax-1 -i $INV -b -m copy -a "src=$1 dest=$CFG mode=0644" >/dev/null 2>&1 \
    || { note "install_cfg $1 FAILED"; return 1; }
}
restart_workers() {
  $ANS workers -i $INV -b -m systemd -a "name=radp-worker state=restarted" >/dev/null 2>&1
  sleep 20
}
restart_coord_wait() {  # restart, then wait for the end-of-schedule marker; $1 = timeout s
  $ANS ax-1 -i $INV -b -m systemd -a "name=radp-coordinator state=restarted daemon_reload=yes" >/dev/null 2>&1
  local t0=$SECONDS start
  sleep 5
  start=$(systemctl show radp-coordinator -p ActiveEnterTimestamp --value)
  while (( SECONDS - t0 < $1 )); do
    if journalctl -u radp-coordinator --no-pager --since "$start" 2>/dev/null | grep -q "freed decoder.layers"; then
      echo $(( SECONDS - t0 )); return 0
    fi
    sleep 10
  done
  return 1
}

# Heartbeat timeouts since $1. Nothing here stops a worker's heartbeats except
# restart_workers, whose timeouts land in the coordinator instance that is
# replaced right after, so callers pass a time later than that and every hit is
# a healthy board marked dead (the injected victim keeps heartbeating). The
# paper's 5 s timeout stands only if the run total is 0.
FALSE_TIMEOUTS=0
check_timeouts() {  # since, label
  local log hits n
  log=$(journalctl -u radp-coordinator --no-pager --since "$1" 2>/dev/null | grep "radp-coordinator\[")
  if [[ -z "$log" ]]; then
    FALSE_TIMEOUTS="unknown"; note "HEARTBEAT $2: no coordinator log lines, not checked"; return
  fi
  hits=$(grep "heartbeat timeout" <<<"$log")
  n=$(grep -c . <<<"$hits")
  [[ "$FALSE_TIMEOUTS" == "unknown" ]] || FALSE_TIMEOUTS=$(( FALSE_TIMEOUTS + n ))
  (( n == 0 )) || printf '%s\n' "# $2" "$hits" >> "$OUT/heartbeat_timeouts.log"
  note "HEARTBEAT $2: $n false timeouts $(grep -o 'heartbeat timeout.*' <<<"$hits" | sort | uniq -c | tr -s ' \n' ' ')"
}
coord_start() { systemctl show radp-coordinator -p ActiveEnterTimestamp --value; }

SAVED="$OUT/cluster.yaml.spread_manual"
make_variants() {
  [[ -f "$SAVED" ]] || cp $CFG "$SAVED"
  "$PY" - "$SAVED" "$OUT" <<'EOF'
import sys, yaml
src, out = sys.argv[1], sys.argv[2]
base = yaml.safe_load(open(src))
auto = yaml.safe_load(open(src))
auto["coordinator"]["schedule_mode"] = "auto"
auto["coordinator"]["profiling"] = {"layer_warmup": 1, "layer_repeats": 3, "layer_seq_length": 32,
    "network_payload_bytes": 1048576, "network_rounds": 10, "wait_timeout_seconds": 600.0}
auto.pop("placement", None); auto.pop("recovery", None)
yaml.safe_dump(auto, open(f"{out}/cluster.yaml.auto", "w"), sort_keys=False)
r = base
r["coordinator"]["backup_placement"] = False
r["recovery"] = {}
yaml.safe_dump(r, open(f"{out}/cluster.yaml.reconf", "w"), sort_keys=False)
EOF
}

cache_off() {
  printf '[Service]\nEnvironment=RADP_PLACEMENT_CACHE=\n' > "$OUT/placement_cache.conf"
  $ANS ax-1 -i $INV -b -m copy -a "src=$OUT/placement_cache.conf dest=$DROPIN mode=0644" >/dev/null 2>&1 \
    || { note "cache_off FAILED"; return 1; }
}

restore() {
  note "RESTORE spread-R manual config, cache on"
  [[ -f "$SAVED" ]] && install_cfg "$SAVED"
  $ANS ax-1 -i $INV -b -m file -a "path=$DROPIN state=absent" >/dev/null 2>&1
  $ANS workers -i $INV -m file -a "path=/tmp/radp_fault.json state=absent" >/dev/null 2>&1
  restart_workers
  local w
  if w=$(restart_coord_wait 1800); then
    note "restored: coordinator ready in ${w}s; $("$PY" -c 'from experiments.b1_ft_fleet import fetch_cluster, _DEFAULT_COORD as C; d=fetch_cluster(C); print("placement", [s["device"] for s in d.get("placement", [])], "recovery", d.get("recovery"))' 2>&1 | tail -1)"
  else
    note "RESTORE: coordinator not ready after 1800 s, check by hand"
  fi
  check_timeouts "$(coord_start)" restore
  note "HEARTBEAT run total: $FALSE_TIMEOUTS false timeouts (must be 0)"
}

run_r_block() {  # name, then driver args
  local name=$1; shift
  if [[ -f "$OUT/$name.json" ]]; then note "SKIP  $name (already finished)"; return 0; fi
  note "START $name"
  local since; since=$(date '+%F %T')
  "$PY" -m experiments.b1_ft_fleet --modes reactive_replacement "$@" \
      --max-tokens 36 --prompt "$PROMPT" --out "$TAG/$name" --checkpoint "$OUT/$name.jsonl"
  local rc=$? n_all n_valid
  n_all=$(grep -c . "$OUT/$name.jsonl" 2>/dev/null); n_all=${n_all:-0}
  n_valid=$(grep -c '"valid": true' "$OUT/$name.jsonl" 2>/dev/null); n_valid=${n_valid:-0}
  note "END   $name rc=$rc trials=$n_all valid=$n_valid"
  check_timeouts "$since" "$name"
}

# ================================================================== main
note "=== campaign_20261205 start (host $(hostname), commit $(git rev-parse --short HEAD))"
if [[ -f "$SAVED" ]]; then
  note "resume: $SAVED exists, re-installing it before preflight"
  install_cfg "$SAVED"
fi
preflight || { note "ABORT: preflight failed, nothing run"; exit 1; }
note "preflight ok"
make_variants || { note "ABORT: could not build config variants"; exit 1; }
trap 'sampler_stop; restore; note "=== campaign_20261205 end"' EXIT
sampler_start
cache_off || exit 1

# ---------------------------------------------------------------- E5
for i in 1 2; do
  if [[ -f "$OUT/E5_auto_stats_$i.json" ]]; then note "SKIP  E5 boot $i"; continue; fi
  note "START E5 boot $i (auto, cache off)"
  install_cfg "$OUT/cluster.yaml.auto" || exit 1
  restart_workers
  t_start=$(date '+%F %T')
  if w=$(restart_coord_wait 3600); then
    cp /tmp/radp_scheduler_stats.json "$OUT/E5_auto_stats_$i.json"
    journalctl -u radp-coordinator --no-pager --since "$t_start" | grep -E "auto-scheduling|placement:|recovery:|cache" \
        > "$OUT/E5_coordinator_$i.log"
    note "END   E5 boot $i ready in ${w}s: $("$PY" -c 'import json,sys;d=json.load(open(sys.argv[1]));print({k:round(v/1e3,1) for k,v in d["phase_ms"].items()}, [s["device"] for s in d["placement"]], d["recovery"])' "$OUT/E5_auto_stats_$i.json")"
  else
    note "E5 boot $i: coordinator not ready after 3600 s"
  fi
  check_timeouts "$(coord_start)" "E5 boot $i"
done

# ---------------------------------------------------------------- Reconfigure
install_cfg "$OUT/cluster.yaml.reconf" || exit 1
restart_workers   # unload E5's auto stages; the driver restarts the coordinator per trial
run_r_block R_pilot --positions 8 --repeats 1
if grep -q '"valid": true' "$OUT/R_pilot.jsonl" 2>/dev/null; then
  run_r_block R_main --positions 4,8,16,24,32 --repeats 2 --shuffle-seed 1501
else
  note "R_pilot not valid: R_main skipped"
fi

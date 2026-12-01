#!/usr/bin/env bash
# Per-node resource sampler for overnight campaigns (R1-5, R3-4, R3-8).
#   resource_sampler.sh <systemd-unit> <out.csv> [interval_s] [max_hours]
# One CSV row per interval: wall time, system MemAvailable and swap in use,
# the unit's main process RSS and peak RSS (VmHWM), and the main NIC's
# cumulative rx/tx bytes. The unit's MainPID is re-read every row, so a
# worker restarted by an "exit" fault shows up as a new pid, not a gap.
# Stops when /tmp/radp_sampler.stop exists or after max_hours (default 16),
# so a sampler can never outlive a campaign by more than that.
# On Jetson CPU and GPU share DRAM: MemAvailable is the number that runs out.
set -u
unit=$1; out=$2; iv=${3:-1}; max_h=${4:-16}
iface=$(ip -o route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }}')
end=$(( $(date +%s) + max_h * 3600 ))
echo "ts,mem_avail_kb,swap_used_kb,proc_rss_kb,proc_hwm_kb,rx_bytes,tx_bytes,pid,iface" > "$out"
while [[ ! -e /tmp/radp_sampler.stop && $(date +%s) -lt $end ]]; do
  pid=$(systemctl show -p MainPID --value "$unit" 2>/dev/null)
  rss=0; hwm=0
  if [[ -n "$pid" && "$pid" != 0 && -r /proc/$pid/status ]]; then
    read -r rss hwm < <(awk '/^VmRSS/{r=$2} /^VmHWM/{h=$2} END{print r+0, h+0}' "/proc/$pid/status")
  fi
  read -r ma sw < <(awk '/^MemAvailable/{a=$2} /^SwapTotal/{t=$2} /^SwapFree/{f=$2} END{print a, t-f}' /proc/meminfo)
  rx=$(cat "/sys/class/net/$iface/statistics/rx_bytes" 2>/dev/null || echo 0)
  tx=$(cat "/sys/class/net/$iface/statistics/tx_bytes" 2>/dev/null || echo 0)
  echo "$(date +%s.%N),$ma,$sw,$rss,$hwm,$rx,$tx,${pid:-0},$iface" >> "$out"
  sleep "$iv"
done

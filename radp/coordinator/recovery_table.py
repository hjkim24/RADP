"""Recovery table R determination (plan.md §3.4, §5.1).

R(j) = argmin over k ≠ j of [T_download(j → k) + T_recompute(k)]
       s.t.  Σ mem(stage(j)) ≤ free_mem(k)

Phase 1 uses a simple greedy heuristic; future work (plan.md §7.2, §8) may
upgrade to R–Ψ alternating optimization.
"""

from __future__ import annotations

from radp.common.types import (
    ClusterSpec,
    DeviceId,
    DeviceProfile,
    NoRecoveryError,
    Placement,
    RecoveryTable,
    Stage,
)


def estimate_download_time(
    spec: ClusterSpec,
    src_stage_bytes: int,
    dst_device_id: DeviceId,
    src_device_id: DeviceId,
) -> float:
    """Seconds to ship src's stage weights into dst's reserve slot.

    Plan.md models this as bandwidth-bound; we add one-way latency for completeness.
    """
    key = (src_device_id, dst_device_id)
    bw = spec.network.bandwidth.get(key)
    lat = spec.network.latency.get(key, 0.0)
    if bw is None or bw <= 0:
        return float("inf")
    return src_stage_bytes / bw + lat


def estimate_recompute_time(
    spec: ClusterSpec,
    src_stage_layers: list[int],
    dst_device_id: DeviceId,
) -> float:
    """Seconds for dst to execute src's stage once after takeover."""
    total = 0.0
    for layer_idx in src_stage_layers:
        layer = spec.layers[layer_idx - 1]
        t = layer.compute_time.get(dst_device_id)
        if t is None:
            return float("inf")
        total += t
    return total


def _stage_bytes(spec: ClusterSpec, stage: Stage) -> int:
    return sum(
        spec.layers[i - 1].memory_bytes
        for i in range(stage.start_layer, stage.end_layer + 1)
    )


def determine_recovery_table(
    spec: ClusterSpec,
    current_placement: Placement,
) -> RecoveryTable:
    """For each device j, choose the backup k minimizing (download + recompute),
    subject to k having enough free memory for j's stage.

    Free memory for k is approximated as `Mem(k) - mem(stage(k))`. This is a
    Phase 1 simplification — fully joint feasibility is left to the DP itself.
    """
    placement_by_device: dict[DeviceId, Stage] = {s.device: s for s in current_placement}

    # Candidate backup hosts. Defaults to the pipeline devices; a spec may
    # widen it so that nodes excluded from the pipeline (too slow to earn a
    # stage, but alive with free memory) can still hold a backup.
    hosts: list[DeviceProfile] = list(spec.backup_hosts or spec.devices)
    seen: set[DeviceId] = set()
    for d in spec.devices:
        if d.id not in {h.id for h in hosts}:
            hosts.append(d)
    hosts = [h for h in hosts if not (h.id in seen or seen.add(h.id))]

    # Precompute each device's own stage byte usage (the "in use" portion).
    self_usage: dict[DeviceId, int] = {
        d.id: _stage_bytes(spec, placement_by_device[d.id]) if d.id in placement_by_device else 0
        for d in hosts
    }
    # Running reservation per device as we assign backups; prevents the
    # heuristic from greedily pointing every source at the fastest peer when
    # that peer cannot actually hold all of them.
    reserved: dict[DeviceId, int] = {d.id: 0 for d in hosts}

    if spec.max_backups_per_host is not None:
        return _capped_recovery_table(
            spec, placement_by_device, hosts, self_usage, spec.max_backups_per_host
        )

    recovery: RecoveryTable = {}
    for j in spec.devices:
        j_stage = placement_by_device.get(j.id)
        if j_stage is None:
            # j has no primary stage; nothing to back up.
            continue
        j_stage_bytes = self_usage[j.id]
        j_stage_layers = list(range(j_stage.start_layer, j_stage.end_layer + 1))

        best_k: DeviceId | None = None
        best_cost = float("inf")
        for k in hosts:
            if k.id == j.id:
                continue
            # Prefer the heartbeat-reported free_memory_bytes (what the device
            # *actually* has available after OS / torch / driver / cache),
            # falling back to total only when free wasn't populated. This
            # closes the EXP-D2.4 OOM cycle: under the legacy
            # total_memory_bytes check, an 8 GB Nano with 700 MB free could
            # still be picked as the backup peer for a 21-layer stage —
            # LoadBackup then drove the board through the kernel-watchdog
            # reboot loop.
            free_budget = k.free_memory_bytes or k.total_memory_bytes
            if spec.eager_backup:
                # Eager: backup peer must have free memory reserved NOW for j's weights.
                free = free_budget - self_usage[k.id] - reserved[k.id]
                if free < j_stage_bytes:
                    continue
            else:
                # Lazy (A5): backup peer only needs to fit weights at failure time,
                # i.e. its free minus its OWN primary stage. Other backups already
                # assigned to this peer would still need to coexist at failure time,
                # but only if multiple simultaneous failures hit at once. For
                # single-failure recovery the loosest feasible check is free - self.
                free = free_budget - self_usage[k.id]
                if free < j_stage_bytes:
                    continue
            cost = estimate_download_time(
                spec, j_stage_bytes, k.id, j.id
            ) + estimate_recompute_time(spec, j_stage_layers, k.id)
            if cost < best_cost:
                best_cost = cost
                best_k = k.id

        if best_k is None:
            raise NoRecoveryError(
                f"Device {j.id} has no viable backup: every peer lacks free memory "
                f"for {j_stage_bytes} bytes (after accounting for backups already "
                f"assigned to peers)."
            )
        recovery[j.id] = best_k
        reserved[best_k] += j_stage_bytes

    return recovery


def _capped_recovery_table(
    spec: ClusterSpec,
    placement_by_device: dict[DeviceId, Stage],
    hosts: list[DeviceProfile],
    self_usage: dict[DeviceId, int],
    cap: int,
) -> RecoveryTable:
    """R with at most ``cap`` backups per host (ClusterSpec.max_backups_per_host).

    Same per-pair cost and memory rule as the greedy pass, but a depth-first
    search: stages with the fewest viable hosts go first, each tries its hosts
    cheapest-first, and a dead end backtracks. Returns the first complete
    assignment, so it is cost-greedy, not cost-optimal.
    ponytail: exponential worst case; fine for the <=8-device fleets the
    scheduler enumerates, swap in a min-cost matching if fleets grow.
    """
    if cap < 1:
        raise ValueError(f"max_backups_per_host must be >= 1, got {cap}")

    def budget(k: DeviceProfile) -> int:
        return (k.free_memory_bytes or k.total_memory_bytes) - self_usage[k.id]

    sources: list[tuple[DeviceId, int, list[tuple[float, DeviceProfile]]]] = []
    for j in spec.devices:
        j_stage = placement_by_device.get(j.id)
        if j_stage is None:
            continue
        j_bytes = self_usage[j.id]
        j_layers = list(range(j_stage.start_layer, j_stage.end_layer + 1))
        cands = sorted(
            (
                (
                    estimate_download_time(spec, j_bytes, k.id, j.id)
                    + estimate_recompute_time(spec, j_layers, k.id),
                    k,
                )
                for k in hosts
                if k.id != j.id and budget(k) >= j_bytes
            ),
            key=lambda c: c[0],
        )
        sources.append((j.id, j_bytes, cands))
    sources.sort(key=lambda s: len(s[2]))

    count: dict[DeviceId, int] = {h.id: 0 for h in hosts}
    reserved: dict[DeviceId, int] = {h.id: 0 for h in hosts}
    recovery: RecoveryTable = {}

    def place(i: int) -> bool:
        if i == len(sources):
            return True
        j, j_bytes, cands = sources[i]
        for _, k in cands:
            if count[k.id] >= cap:
                continue
            # Eager backups coexist in memory; lazy ones only at failure time.
            if spec.eager_backup and budget(k) - reserved[k.id] < j_bytes:
                continue
            recovery[j] = k.id
            count[k.id] += 1
            reserved[k.id] += j_bytes
            if place(i + 1):
                return True
            del recovery[j]
            count[k.id] -= 1
            reserved[k.id] -= j_bytes
        return False

    if not place(0):
        raise NoRecoveryError(
            f"No backup mapping with at most {cap} backup(s) per host fits "
            f"memory for every stage."
        )
    return recovery

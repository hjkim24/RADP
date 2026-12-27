"""Optimality gap of the joint placement heuristic.

Offline, no fleet. Compares three procedures on the same instances:

  joint     : production solver, Scheduler.solve_alternating_best_order
              (exhaustive ordered subsets x [greedy R <-> exact DP] alternation)
  cost-first: cost-only DP over every ordered subset, then greedy R on the winner
              (the sequential baseline of Section IV-E)
  oracle    : exhaustive over ordered subset x contiguous partition, accepting a
              placement iff SOME backup mapping R satisfies Eq. (mem); exact R by
              backtracking. Same cost model as the DP (throughput mode, max stage).

The objective does not depend on R (R only gates feasibility), so the oracle's
optimum is the true optimum of the joint problem under the paper's model.
Backup hosts = pipeline devices (production scope), eager reservation.

Instance families:
  350m   : saved 2026-08-30 OPT-350M snapshot (CUDA workers), free-memory caps swept
  7b-geo : OPT-6.7B memory geometry (32 x 407 MB, measured free memory) with the
           350M per-device layer times scaled -- semi-synthetic, no 7B timing saved
  random : seeded synthetic instances, 3-5 devices, 8-14 layers, tight memory

Usage: .venv/bin/python -m experiments.placement_optimality_gap [n_random]
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import random
import sys
import time
from dataclasses import replace
from itertools import combinations, permutations
from pathlib import Path

from experiments.d29_coupling_threshold import MB, build_spec
from radp.common.types import (
    SLO,
    ClusterSpec,
    DeviceId,
    DeviceProfile,
    LayerIdx,
    LayerProfile,
    NetworkProfile,
    NoFeasibleSolutionError,
    NoRecoveryError,
)
from radp.coordinator.recovery_table import determine_recovery_table
from radp.coordinator.scheduler import Scheduler

RESULTS = Path(__file__).parent / "results"
SNAP_350M = RESULTS / "b1_steady_single_parity_20260830.json"
SNAP_7B = RESULTS / "d29_coupling_threshold_20260902.json"
CUDA_POOL = ["on-1", "on-2", "on-6", "ao-1", "ao-2"]


def budget(d: DeviceProfile) -> int:
    return d.free_memory_bytes or d.total_memory_bytes


# ---------------------------------------------------------------- oracle
def exists_backup_mapping(stages, budgets) -> bool:
    """stages = [(device, bytes)]; one backup per stage on another pipeline
    device, each host keeping self + reserved backups <= budget (Eq. mem)."""
    resid = {d: budgets[d] - b for d, b in stages}
    order = sorted(stages, key=lambda s: -s[1])

    def place(i: int) -> bool:
        if i == len(order):
            return True
        dev, b = order[i]
        for h in resid:
            if h == dev or resid[h] < b:
                continue
            resid[h] -= b
            if place(i + 1):
                return True
            resid[h] += b
        return False

    return place(0)


def oracle(spec: ClusterSpec):
    L = len(spec.layers)
    mem = [0]
    for lp in spec.layers:
        mem.append(mem[-1] + lp.memory_bytes)
    budgets = {d.id: budget(d) for d in spec.devices}
    best = [math.inf, None]
    for k in range(2, len(spec.devices) + 1):
        for subset in combinations(spec.devices, k):
            for perm in permutations(subset):
                sch = Scheduler(replace(spec, devices=list(perm)))
                ids = [d.id for d in perm]
                comm = [0.0] + [sch._comm_time(ids[i - 1], ids[i]) for i in range(1, k)]
                if any(math.isinf(c) for c in comm):
                    continue
                cost: dict = {}

                def stage_cost(n, s, e):
                    key = (n, s, e)
                    if key not in cost:
                        cost[key] = sch._stage_time_with_interference(ids[n], s, e, k) + comm[n]
                    return cost[key]

                def dfs(n, pos, cur, stages):
                    last = n == k - 1
                    ends = [L] if last else range(pos + 1, L - (k - 1 - n) + 1)
                    for e in ends:
                        b = mem[e] - mem[pos]
                        if b > budgets[ids[n]]:
                            break  # longer stages only get bigger
                        c = max(cur, stage_cost(n, pos + 1, e))
                        if c >= best[0] - 1e-12:
                            continue
                        st = stages + [(ids[n], b, pos + 1, e)]
                        if last:
                            if exists_backup_mapping([(d, bb) for d, bb, _, _ in st], budgets):
                                best[0], best[1] = c, st
                        else:
                            dfs(n + 1, e, c, st)

                dfs(0, 0, 0.0, [])
    return best[0], best[1]


# ---------------------------------------------------------------- heuristics
def joint(spec: ClusterSpec):
    try:
        res = Scheduler(spec).solve_alternating_best_order(max_search_devices=8)
    except (NoFeasibleSolutionError, NoRecoveryError):
        return math.inf, None
    assert eq_mem_holds(spec, res.placement, res.recovery), "joint returned an Eq.(mem) violation"
    return res.max_stage_time, res


def cost_first(spec: ClusterSpec):
    best, best_res, best_perm = math.inf, None, None
    for k in range(2, len(spec.devices) + 1):
        for subset in combinations(spec.devices, k):
            for perm in permutations(subset):
                try:
                    res = Scheduler(replace(spec, devices=list(perm))).solve(recovery={})
                except NoFeasibleSolutionError:
                    continue
                if res.max_stage_time < best - 1e-12:
                    best, best_res, best_perm = res.max_stage_time, res, perm
    if best_res is None:
        return math.inf
    try:
        determine_recovery_table(replace(spec, devices=list(best_perm)), best_res.placement)
    except NoRecoveryError:
        return math.inf
    return best


def eq_mem_holds(spec, placement, recovery) -> bool:
    size = {s.device: sum(spec.layers[i - 1].memory_bytes
                          for i in range(s.start_layer, s.end_layer + 1)) for s in placement}
    load = dict(size)
    for src, host in recovery.items():
        if src in size:
            if host == src:
                return False
            load[host] = load.get(host, 0) + size[src]
    by_id = {d.id: d for d in spec.devices}
    return all(load[d] <= budget(by_id[d]) for d in load) and set(recovery) >= set(size)


# ---------------------------------------------------------------- instances
def pool_spec(spec: ClusterSpec, pool: list[str]) -> ClusterSpec:
    return replace(spec, devices=[d for d in spec.devices if str(d.id) in pool], backup_hosts=None)


def instances_350m():
    snap = json.loads(SNAP_350M.read_text())["scheduler"]
    for cap in [2000, 1500, 1200, 1000, 900, 800, 700, 600, 550, 500, 450, 400, 350, 300, 250]:
        yield f"350m@{cap}MB", pool_spec(build_spec(snap, cap * MB), CUDA_POOL)


def instances_7b_geo():
    s350 = json.loads(SNAP_350M.read_text())["scheduler"]
    d7 = json.loads(SNAP_7B.read_text())
    L, per_layer = d7["num_layers"], d7["per_layer_bytes"]
    # mean 350M per-layer time per device, scaled so ao-1 decodes 32 layers in ~0.45 s
    mean = {k: sum(lp["compute_time"][k] for lp in s350["layer_profiles"]) / len(s350["layer_profiles"])
            for k in CUDA_POOL}
    scale = 0.45 / (L * mean["ao-1"])
    snap = {
        "model_id": "opt-6.7b-geometry",
        "device_profiles": [
            {"id": p["id"], "total_memory_bytes": p["total_memory_bytes"],
             "compute_throughput": p["compute_throughput"],
             "free_memory_bytes": d7["uncapped_free_bytes"].get(p["id"]) or p["free_memory_bytes"]}
            for p in s350["device_profiles"] if p["id"] in CUDA_POOL],
        "layer_profiles": [
            {"layer_idx": i + 1, "memory_bytes": per_layer,
             "compute_time": {k: mean[k] * scale for k in CUDA_POOL}} for i in range(L)],
        "network_profile": s350["network_profile"],
    }
    for cap in [23000, 16000, 12000, 10000, 8000, 7000, 6500]:
        yield f"7b-geo@{cap}MB", build_spec(snap, cap * MB)


def instances_random(n: int, seed: int = 20261027):
    rng = random.Random(seed)
    for idx in range(n):
        M, L = rng.randint(3, 5), rng.randint(8, 14)
        ids = [DeviceId(f"d{i}") for i in range(M)]
        speed = {d: rng.uniform(0.3, 1.0) for d in ids}
        mems = [rng.randint(1, 3) for _ in range(L)]
        total = sum(mems)
        # per-device budget between "model barely fits with backups" and "loose"
        caps = {d: int(total * rng.uniform(0.35, 0.9)) for d in ids}
        layers = [LayerProfile(layer_idx=LayerIdx(i + 1), memory_bytes=mems[i],
                               compute_time={d: mems[i] * 0.01 / speed[d] * rng.uniform(0.9, 1.1)
                                             for d in ids}) for i in range(L)]
        bw = {(a, b): rng.uniform(5e6, 5e7) for a in ids for b in ids if a != b}
        lat = {k: rng.uniform(1e-3, 5e-3) for k in bw}
        spec = ClusterSpec(
            devices=[DeviceProfile(id=d, total_memory_bytes=caps[d], compute_throughput=speed[d],
                                   free_memory_bytes=caps[d]) for d in ids],
            layers=layers, network=NetworkProfile(bandwidth=bw, latency=lat),
            slo=SLO(ttft_seconds=10.0, tbt_seconds=10.0), optimization_mode="throughput",
            eager_backup=True, hop_overhead_seconds=0.008, target_concurrency=16,
            thread_pool_size=30, stage_count_penalty_seconds=0.0)
        yield f"rand{idx:03d}(M={M},L={L})", spec


# ---------------------------------------------------------------- main
def run(name, spec):
    t0 = time.perf_counter(); opt, opt_st = oracle(spec); t_opt = time.perf_counter() - t0
    t0 = time.perf_counter(); j, _ = joint(spec); t_j = time.perf_counter() - t0
    cf = cost_first(spec)
    # Self-check: anything the heuristics find is in the oracle's feasible set.
    assert opt <= j + 1e-9 and opt <= cf + 1e-9, f"{name}: oracle {opt} worse than heuristic {j}/{cf}"
    gap = None if math.isinf(j) or math.isinf(opt) else (j - opt) / opt
    row = {"instance": name, "oracle": opt, "joint": j, "cost_first": cf,
           "oracle_feasible": not math.isinf(opt), "joint_feasible": not math.isinf(j),
           "cost_first_feasible": not math.isinf(cf), "joint_gap": gap,
           "oracle_s": round(t_opt, 3), "joint_s": round(t_j, 3),
           "oracle_placement": [f"{d}[{s}..{e}]" for d, _, s, e in opt_st] if opt_st else None}
    f = lambda x: "  INF" if math.isinf(x) else f"{x*1000:7.2f}"
    print(f"{name:22} oracle {f(opt)}  joint {f(j)}  cost-first {f(cf)}  "
          f"gap {'-' if gap is None else f'{gap*100:5.2f}%'}  t {t_opt:6.1f}s/{t_j:5.1f}s", flush=True)
    return row


def summarize(rows, label):
    feas = [r for r in rows if r["oracle_feasible"]]
    found = [r for r in feas if r["joint_feasible"]]
    gaps = [r["joint_gap"] for r in found]
    return {
        "family": label, "instances": len(rows), "oracle_feasible": len(feas),
        "joint_found": len(found), "joint_missed": len(feas) - len(found),
        "cost_first_found": sum(r["cost_first_feasible"] for r in feas),
        "joint_optimal": sum(g < 1e-9 for g in gaps),
        "gap_mean": sum(gaps) / len(gaps) if gaps else None,
        "gap_max": max(gaps) if gaps else None,
    }


def main():
    n_random = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    out = {"experiment": "placement_optimality_gap", "families": {}, "summary": []}
    for label, gen in (("350m", instances_350m()), ("7b-geo", instances_7b_geo()),
                       ("random", instances_random(n_random))):
        print(f"\n=== {label} ===")
        rows = [run(name, spec) for name, spec in gen]
        out["families"][label] = rows
        out["summary"].append(summarize(rows, label))
        print(json.dumps(out["summary"][-1]))
    path = RESULTS / f"placement_optimality_gap_{_dt.date.today():%Y%m%d}.json"
    path.write_text(json.dumps(out, indent=1, default=str))
    print("wrote", path)


if __name__ == "__main__":
    main()

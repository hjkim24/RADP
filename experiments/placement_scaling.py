"""Solver runtime vs fleet size: joint heuristic vs exhaustive oracle.

Each (instance, solver) runs in its own child process so wall time and peak RSS
are per-solve; a child that exceeds TIMEOUT_S is recorded as a timeout.

Families:
  350m-8w : saved OPT-350M 8-worker snapshot (4 CUDA + 4 slow devices), 24 layers,
            first M devices of a fixed order, M = 5..8, caps uncapped/600/400 MB
  synth32 : synthetic 32-layer instances with near-homogeneous devices (the hard
            case for the oracle's pruning), M = 6..8, loose and tight memory

Usage: .venv/bin/python -m experiments.placement_scaling [workers]
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import random
import resource
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from experiments.d29_coupling_threshold import MB, build_spec
from experiments.placement_optimality_gap import joint, oracle
from radp.common.types import (
    SLO,
    ClusterSpec,
    DeviceId,
    DeviceProfile,
    LayerIdx,
    LayerProfile,
    NetworkProfile,
)

RESULTS = Path(__file__).parent / "results"
SNAP_8W = RESULTS / "opt350m_3tier_8w_maxn_baseline.json"
ORDER_8W = ["ao-1", "on-1", "on-2", "on-6", "ao-2", "on-5", "on-3", "on-4"]
TIMEOUT_S = 3600


def _find_snapshot(o):
    if isinstance(o, dict):
        if "layer_profiles" in o and "device_profiles" in o:
            return o
        for v in o.values():
            r = _find_snapshot(v)
            if r:
                return r
    return None


def synth32(M: int, tight: bool, seed: int) -> ClusterSpec:
    rng = random.Random(seed)
    L = 32
    ids = [DeviceId(f"d{i}") for i in range(M)]
    speed = {d: rng.uniform(0.7, 1.0) for d in ids}
    per_layer = 400 * MB
    # self + one backup copy needs 2L layer-slots fleet-wide; tight leaves 10-30% slack
    frac = (2.2 / M, 2.6 / M) if tight else (0.6, 0.7)
    cap = {d: int(L * per_layer * rng.uniform(*frac)) for d in ids}
    layers = [LayerProfile(layer_idx=LayerIdx(i + 1), memory_bytes=per_layer,
                           compute_time={d: 0.012 / speed[d] * rng.uniform(0.95, 1.05) for d in ids})
              for i in range(L)]
    bw = {(a, b): rng.uniform(2e7, 4e7) for a in ids for b in ids if a != b}
    lat = {k: rng.uniform(1e-3, 4e-3) for k in bw}
    return ClusterSpec(
        devices=[DeviceProfile(id=d, total_memory_bytes=cap[d], compute_throughput=speed[d],
                               free_memory_bytes=cap[d]) for d in ids],
        layers=layers, network=NetworkProfile(bandwidth=bw, latency=lat),
        slo=SLO(ttft_seconds=10.0, tbt_seconds=10.0), optimization_mode="throughput",
        eager_backup=True, hop_overhead_seconds=0.008, target_concurrency=16,
        thread_pool_size=30, stage_count_penalty_seconds=0.0)


def instances() -> list[tuple[str, int]]:
    """(name, M) list; build_instance(name) reconstructs the spec in the child."""
    out = []
    for M in (5, 6, 7, 8):
        for cap in ("none", "600", "400"):
            out.append((f"350m-8w|M={M}|cap={cap}", M))
    for M in (6, 7, 8):
        for tight in (False, True):
            out.append((f"synth32|M={M}|{'tight' if tight else 'loose'}", M))
    return out


def build_instance(name: str) -> ClusterSpec:
    fam, m, opt = name.split("|")
    M = int(m.split("=")[1])
    if fam == "350m-8w":
        snap = _find_snapshot(json.loads(SNAP_8W.read_text()))
        snap.setdefault("model_id", "opt-350m")
        cap = opt.split("=")[1]
        spec = build_spec(snap, None if cap == "none" else int(cap) * MB)
        by_id = {str(d.id): d for d in spec.devices}
        return replace(spec, devices=[by_id[i] for i in ORDER_8W[:M]])
    return synth32(M, opt == "tight", seed=20261027 + M)


def child(name: str, solver: str) -> None:
    spec = build_instance(name)
    t0 = time.perf_counter()
    val = (oracle if solver == "oracle" else joint)(spec)[0]
    dt = time.perf_counter() - t0
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS
    print(json.dumps({"value": None if math.isinf(val) else val, "seconds": dt, "max_rss_mb": rss / MB}))


def run_job(name: str, solver: str) -> dict:
    try:
        p = subprocess.run([sys.executable, "-m", "experiments.placement_scaling", "--child", name, solver],
                           capture_output=True, text=True, timeout=TIMEOUT_S)
        r = json.loads(p.stdout.strip().splitlines()[-1])
    except subprocess.TimeoutExpired:
        r = {"value": None, "seconds": None, "max_rss_mb": None, "timeout": True}
    r.update(instance=name, solver=solver)
    print(json.dumps(r), flush=True)
    return r


def main() -> None:
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    jobs = [(n, s) for n, _ in instances() for s in ("oracle", "joint")]
    # longest first so the 8-device joint solves don't start last
    jobs.sort(key=lambda j: -int(j[0].split("|")[1].split("=")[1]))
    with ThreadPoolExecutor(workers) as ex:
        rows = list(ex.map(lambda j: run_job(*j), jobs))
    path = RESULTS / f"placement_scaling_{_dt.date.today():%Y%m%d}.json"
    path.write_text(json.dumps({"experiment": "placement_scaling", "timeout_s": TIMEOUT_S,
                                "workers": workers, "rows": rows}, indent=1))
    print("wrote", path)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(sys.argv[2], sys.argv[3])
    else:
        main()

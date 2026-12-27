"""7B optimality gap and run-to-run placement stability from the E5 profiles.

Offline. Reads the two auto-mode boots of tmc1205 (measured OPT-6.7B layer
times, free memory, links) and compares the production search with the
exhaustive oracle of placement_optimality_gap under the deployed settings
(target_concurrency 1, at most one backup per host). Each boot's placement is
also priced under the other boot's profile.

CAVEAT: during tmc1205 on-2's memory clock was capped at 2133 MHz (other Nanos
3199 MHz), so on-2's layer times are ~40% high. The "on-2 fixed" instances
replace them with the mean of the other three Nanos, an estimate, not data.

Usage: .venv/bin/python -m experiments.placement_gap_7b
"""

from __future__ import annotations

import json
import time
from dataclasses import replace

import experiments.placement_optimality_gap as pog
from experiments.d29_coupling_threshold import build_spec
from radp.coordinator.scheduler import Scheduler

NANOS = ("on-1", "on-5", "on-6")


def capped_mapping_exists(stages, budgets) -> bool:
    """placement_optimality_gap.exists_backup_mapping with one backup per host."""
    resid = {d: budgets[d] - b for d, b in stages}
    order = sorted(stages, key=lambda s: -s[1])

    def place(i: int, free: frozenset) -> bool:
        if i == len(order):
            return True
        dev, b = order[i]
        return any(h != dev and resid[h] >= b and place(i + 1, free - {h}) for h in free)

    return place(0, frozenset(resid))


def spec_of(snap: dict):
    # activation_bytes: what the coordinator derived live (hidden 4096 x fp16 x batch 1)
    return replace(build_spec(snap, None), target_concurrency=1, max_backups_per_host=1,
                   activation_bytes=8192)


def fix_on2(snap: dict) -> dict:
    s = json.loads(json.dumps(snap))
    for lp in s["layer_profiles"]:
        ct = lp["compute_time"]
        ct["on-2"] = sum(ct[n] for n in NANOS) / len(NANOS)
    return s


def price(spec, placement) -> float:
    """Max stage time of a given placement under this spec's profile."""
    by_id = {str(d.id): d for d in spec.devices}
    sch = Scheduler(replace(spec, devices=[by_id[p["device"]] for p in placement]))
    ids = [by_id[p["device"]].id for p in placement]
    n = len(ids)
    return max(sch._stage_time_with_interference(ids[i], p["start"], p["end"], n)
               + (sch._comm_time(ids[i - 1], ids[i]) if i else 0.0)
               for i, p in enumerate(placement))


def main() -> None:
    pog.exists_backup_mapping = capped_mapping_exists
    # self-check: two stages may not share the only roomy host
    assert not capped_mapping_exists([("a", 1), ("b", 1), ("c", 9)], {"a": 2, "b": 2, "c": 99})
    assert capped_mapping_exists([("a", 1), ("b", 1)], {"a": 2, "b": 2})

    snaps = {i: json.load(open(pog.RESULTS / f"tmc1205/E5_auto_stats_{i}.json")) for i in (1, 2)}
    out = {"rows": []}
    for i, snap in snaps.items():
        live = snap["scheduler_result"]["max_stage_time_seconds"]
        p = price(spec_of(snap), snap["placement"])
        assert abs(p - live) < 1e-6, f"boot {i}: repriced {p} != live {live}; spec mismatch"
        other = price(spec_of(snap), snaps[3 - i]["placement"])
        out[f"boot{i}"] = {"live_ms": live * 1e3, "other_boots_placement_ms": other * 1e3}
        print(f"boot {i}: own {live*1e3:.3f} ms, other boot's placement {other*1e3:.3f} ms "
              f"({(other/live-1)*100:+.2f}%)", flush=True)
    for name, snap in [(f"boot{i}", s) for i, s in snaps.items()] + \
                      [(f"boot{i} on-2 fixed", fix_on2(s)) for i, s in snaps.items()]:
        spec = spec_of(snap)
        t = time.perf_counter(); opt, st = pog.oracle(spec); t_o = time.perf_counter() - t
        t = time.perf_counter(); j, res = pog.joint(spec); t_j = time.perf_counter() - t
        row = {"instance": name, "oracle_ms": opt * 1e3, "joint_ms": j * 1e3, "gap_pct": (j / opt - 1) * 100,
               "oracle_s": t_o, "joint_s": t_j,
               "oracle_placement": [f"{d}[{s}..{e}]" for d, _, s, e in st],
               "joint_placement": [f"{s.device}[{s.start_layer}..{s.end_layer}]" for s in res.placement]}
        assert opt <= j + 1e-9
        out["rows"].append(row)
        print(json.dumps(row), flush=True)
    path = pog.RESULTS / "tmc1205/placement_gap_7b.json"
    path.write_text(json.dumps(out, indent=1))
    print("wrote", path)


if __name__ == "__main__":
    main()

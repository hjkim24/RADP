"""B1 protection cost at 7B — steady-state throughput of protection off /
single parity / double parity / replication, over N rounds.

Per cell: worker KV-ship drop-in + coordinator mode/k drop-ins, coordinator
restart, one discarded primer request, then ``--requests`` requests whose
per-step latencies land in the row. Each round visits the four cells in its
own order (``--shuffle-seed``; otherwise the three fixed orders of the 0830
protocol are cycled). The statistic is the per-round PAIRED change vs the
same round's protection-off cell, reported with a t-based 95% CI
(R2-5 / R3-6).

Unattended use (2026-12-02): ``--checkpoint`` appends every finished cell as
one JSON line and a rerun skips (round, mode) pairs already recorded; a cell
that fails gets one retry, then an error row, and the run moves on. Rows
carry ``code_version``. ``--out-dir`` keeps a campaign's files apart.

Run from the repo root:
    nohup .venv/bin/python -m experiments.b1_steady_7b --rounds 20 \
        --shuffle-seed 1401 --out-dir tmc1204 \
        --checkpoint experiments/results/tmc1204/F_steady.jsonl < /dev/null >> LOG 2>&1 &
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import random
import statistics
import time
from typing import Any

import grpc

from experiments._harness import RESULTS_DIR
from experiments.b1_ft_fleet import (
    _DEFAULT_COORD,
    _DEFAULT_COORD_HOST,
    _DEFAULT_COORD_SSH,
    _DEFAULT_SSH_KEY,
    _code_version,
    disarm_all_faults,
    fetch_placement,
    restart_coordinator_and_wait,
    set_parity_k,
    set_recovery_mode,
    set_worker_parity,
)
from experiments.run_e2e_remote import _GRPC_OPTIONS, _bench_one_request, _percentile
from radp.common.logging_utils import configure_logging, get_logger
from radp.common.proto import radp_pb2_grpc

log = get_logger("b1_steady_7b")

# mode -> (worker KV-ship on, coordinator recovery mode, parity k)
CELLS: dict[str, tuple[bool, str, int]] = {
    "protection_off": (False, "surgical", 1),
    "single_parity": (True, "parity", 1),
    "double_parity": (True, "parity", 2),
    "replication": (True, "replicate", 1),
}
# Rotated per round so warm-up / drift cannot systematically favor one mode.
ROUND_ORDERS = [
    ["replication", "double_parity", "single_parity", "protection_off"],
    ["protection_off", "single_parity", "double_parity", "replication"],
    ["double_parity", "protection_off", "replication", "single_parity"],
]


def run_cell(coord: str, prompt: str, requests: int, max_tokens: int) -> dict[str, Any]:
    ch = grpc.insecure_channel(coord, options=_GRPC_OPTIONS)
    stub = radp_pb2_grpc.CoordinatorServiceStub(ch)
    _bench_one_request(stub, prompt, max_tokens)  # primer, discarded
    per_request = [_bench_one_request(stub, prompt, max_tokens)
                   for _ in range(requests)]
    ch.close()
    tbt = [x for r in per_request for x in r["tbt_seconds_each"]]
    return {
        "per_request": per_request,
        "tbt_seconds": {"p50": _percentile(tbt, 0.5), "p95": _percentile(tbt, 0.95),
                        "n": len(tbt)},
        "ttft_seconds": {"p50": _percentile([r["ttft_seconds"] for r in per_request], 0.5)},
        "throughput_tokens_per_sec": statistics.mean(
            r["throughput_tokens_per_sec"] for r in per_request),
        "decoded_texts_identical": len({r["decoded_text"] for r in per_request}) == 1,
    }


def _t975(df: int) -> float:
    """Two-sided 95% Student-t quantile (no scipy on the coordinator)."""
    table = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
             8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160,
             14: 2.145, 15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093,
             20: 2.086, 25: 2.060, 30: 2.042}
    if df <= 0:
        return float("nan")
    if df in table:
        return table[df]
    for k in sorted(table):
        if k > df:
            return table[k]  # conservative: next larger tabulated df
    return 1.96


def round_order(rnd: int, shuffle_seed: int | None) -> list[str]:
    if shuffle_seed is None:
        return list(ROUND_ORDERS[(rnd - 1) % len(ROUND_ORDERS)])
    order = list(CELLS)
    random.Random(shuffle_seed * 1000 + rnd).shuffle(order)
    return order


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Paired per-round statistics over the rounds where every cell is valid
    and all cells decoded the same text."""
    by_round: dict[int, dict[str, dict[str, Any]]] = {}
    for r in rows:
        by_round.setdefault(int(r["round"]), {})[r["mode"]] = r
    complete = []
    for rnd, cells in sorted(by_round.items()):
        if set(cells) != set(CELLS) or not all(c.get("valid") for c in cells.values()):
            continue
        texts = {c["cell"]["per_request"][0]["decoded_text"] for c in cells.values()}
        if len(texts) != 1:
            continue
        complete.append((rnd, cells))
    out: dict[str, Any] = {"rounds_used": [rnd for rnd, _ in complete],
                           "rounds_total": len(by_round), "modes": {}}
    for mode in CELLS:
        tput = [c[mode]["cell"]["throughput_tokens_per_sec"] for _, c in complete]
        p50 = [c[mode]["cell"]["tbt_seconds"]["p50"] * 1e3 for _, c in complete]
        d_tput = [(c[mode]["cell"]["throughput_tokens_per_sec"]
                   / c["protection_off"]["cell"]["throughput_tokens_per_sec"] - 1) * 100
                  for _, c in complete]
        d_p50 = [(c[mode]["cell"]["tbt_seconds"]["p50"]
                  / c["protection_off"]["cell"]["tbt_seconds"]["p50"] - 1) * 100
                 for _, c in complete]
        n = len(d_tput)

        def mean_ci(xs: list[float]) -> tuple[float, float, float]:
            if not xs:
                return float("nan"), float("nan"), float("nan")
            m = statistics.mean(xs)
            sd = statistics.stdev(xs) if len(xs) > 1 else float("nan")
            hw = _t975(len(xs) - 1) * sd / math.sqrt(len(xs)) if len(xs) > 1 else float("nan")
            return m, sd, hw

        tm, ts, _ = mean_ci(tput)
        pm, ps, _ = mean_ci(p50)
        dm, ds, dh = mean_ci(d_tput)
        qm, qs, qh = mean_ci(d_p50)
        out["modes"][mode] = {
            "n_rounds": n,
            "throughput_mean": tm, "throughput_std": ts,
            "tbt_p50_ms_mean": pm, "tbt_p50_ms_std": ps,
            "delta_tput_vs_off_pct_mean": dm, "delta_tput_vs_off_pct_std": ds,
            "delta_tput_vs_off_pct_ci95": dh,
            "delta_tbt_p50_vs_off_pct_mean": qm, "delta_tbt_p50_vs_off_pct_std": qs,
            "delta_tbt_p50_vs_off_pct_ci95": qh,
        }
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--coord", default=_DEFAULT_COORD)
    p.add_argument("--coord-host", default=_DEFAULT_COORD_HOST)
    p.add_argument("--coord-ssh", default=_DEFAULT_COORD_SSH)
    p.add_argument("--ssh-key", default=_DEFAULT_SSH_KEY)
    p.add_argument("--requests", type=int, default=10)
    p.add_argument("--max-tokens", type=int, default=20)
    p.add_argument("--prompt", default="The quick brown fox")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--shuffle-seed", type=int, default=None,
                   help="per-round random cell order (default: the 3 fixed 0830 orders)")
    p.add_argument("--checkpoint", default=None,
                   help="JSONL: append each cell, skip finished (round, mode) on rerun")
    p.add_argument("--out-dir", default="",
                   help="subdirectory of experiments/results for this run's files")
    args = p.parse_args()
    configure_logging()
    date = f"{_dt.date.today():%Y%m%d}"
    out_dir = RESULTS_DIR / args.out_dir if args.out_dir else RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    code_version = _code_version()
    log.info("code version %s", code_version)

    rows: list[dict[str, Any]] = []
    done: set[tuple[int, str]] = set()
    if args.checkpoint and os.path.exists(args.checkpoint):
        with open(args.checkpoint) as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("valid"):
                        rows.append(r)
                        done.add((int(r["round"]), r["mode"]))
        log.info("checkpoint %s: %d valid cell(s) done, resuming", args.checkpoint, len(done))

    def save(row: dict[str, Any]) -> None:
        if row.get("valid"):
            rows.append(row)
        if args.checkpoint:
            with open(args.checkpoint, "a") as f:
                f.write(json.dumps(row) + "\n")
                f.flush()
                os.fsync(f.fileno())

    disarm_all_faults()
    current_ship: bool | None = None
    for rnd in range(1, args.rounds + 1):
        order = round_order(rnd, args.shuffle_seed)
        for mode in order:
            if (rnd, mode) in done:
                continue
            ship, rec_mode, k = CELLS[mode]
            for attempt in (1, 2):
                try:
                    if ship != current_ship:
                        set_worker_parity(ship)
                        current_ship = ship
                    set_recovery_mode(args.coord_host, rec_mode)
                    set_parity_k(args.coord_host, k)
                    restart_coordinator_and_wait(args.coord_host, args.coord_ssh, args.ssh_key)
                    placement = fetch_placement(args.coord)
                    t0 = time.time()
                    cell = run_cell(args.coord, args.prompt, args.requests, args.max_tokens)
                    cell["placement"] = placement
                    cell["wall_seconds"] = time.time() - t0
                    save({"round": rnd, "mode": mode, "order": order, "cell": cell,
                          "valid": bool(cell["decoded_texts_identical"]),
                          "code_version": code_version})
                    log.info("[r%d %-14s] tput=%.3f tok/s  tbt p50=%.1f ms  identical=%s",
                             rnd, mode, cell["throughput_tokens_per_sec"],
                             cell["tbt_seconds"]["p50"] * 1e3, cell["decoded_texts_identical"])
                    break
                except Exception as exc:  # noqa: BLE001
                    log.warning("[r%d %-14s] attempt %d/2 failed: %r", rnd, mode, attempt, exc)
                    current_ship = None  # re-assert the drop-in on the retry
                    if attempt == 2:
                        save({"round": rnd, "mode": mode, "order": order, "valid": False,
                              "error": repr(exc), "code_version": code_version})
                    else:
                        time.sleep(120)

    agg = aggregate(rows)
    for mode, a_ in agg["modes"].items():
        log.info("[agg n=%d] %-14s tput=%.3f±%.3f tok/s  Δtput=%+.2f%% ±%.2f (95%% CI)  "
                 "Δtbt p50=%+.2f%% ±%.2f",
                 a_["n_rounds"], mode, a_["throughput_mean"], a_["throughput_std"],
                 a_["delta_tput_vs_off_pct_mean"], a_["delta_tput_vs_off_pct_ci95"],
                 a_["delta_tbt_p50_vs_off_pct_mean"], a_["delta_tbt_p50_vs_off_pct_ci95"])
    out = out_dir / "steady_summary.json"
    out.write_text(json.dumps({
        "experiment": "b1_steady_7b", "date": date, "code_version": code_version,
        "config": {"coord": args.coord, "requests": args.requests,
                   "max_tokens": args.max_tokens, "prompt": args.prompt,
                   "rounds": args.rounds, "shuffle_seed": args.shuffle_seed},
        "aggregate": agg,
    }, indent=2))
    log.info("wrote %s", out)

    # Restore the fleet's standing config (the 0830 protocol's restore step).
    set_worker_parity(False)
    set_recovery_mode(args.coord_host, "surgical")
    set_parity_k(args.coord_host, 1)
    restart_coordinator_and_wait(args.coord_host, args.coord_ssh, args.ssh_key)
    log.info("fleet restored: worker KV-ship off, surgical, k=1")


if __name__ == "__main__":
    main()

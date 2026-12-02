"""Protection-cost driver: round ordering and paired aggregation (no fleet)."""

from __future__ import annotations

import math

from experiments.b1_steady_7b import CELLS, aggregate, round_order


def _row(rnd, mode, tput, p50=0.3, text="x", valid=True):
    return {"round": rnd, "mode": mode, "valid": valid,
            "cell": {"throughput_tokens_per_sec": tput, "tbt_seconds": {"p50": p50},
                     "per_request": [{"decoded_text": text}]}}


def test_round_order_is_a_seeded_permutation():
    a = [round_order(r, 7) for r in range(1, 6)]
    assert all(sorted(o) == sorted(CELLS) for o in a)
    assert a == [round_order(r, 7) for r in range(1, 6)]  # deterministic
    assert len({tuple(o) for o in a}) > 1                 # not one fixed order
    assert round_order(1, None) == round_order(4, None)   # legacy 3-cycle


def test_aggregate_paired_delta_and_ci():
    rows = []
    for rnd, off in enumerate([2.0, 2.2, 1.8], start=1):  # drift between rounds
        rows += [_row(rnd, "protection_off", off),
                 _row(rnd, "single_parity", off * 0.99),  # exactly -1 % each round
                 _row(rnd, "double_parity", off * 0.97),
                 _row(rnd, "replication", off * 0.95)]
    agg = aggregate(rows)
    assert agg["rounds_used"] == [1, 2, 3]
    sp = agg["modes"]["single_parity"]
    assert math.isclose(sp["delta_tput_vs_off_pct_mean"], -1.0, abs_tol=1e-9)
    assert sp["delta_tput_vs_off_pct_ci95"] < 1e-9        # pairing removes the drift
    assert agg["modes"]["protection_off"]["delta_tput_vs_off_pct_mean"] == 0


def test_aggregate_drops_incomplete_or_divergent_rounds():
    rows = [_row(1, m, 2.0) for m in CELLS]
    rows += [_row(2, m, 2.0) for m in CELLS if m != "replication"]           # incomplete
    rows += [_row(3, m, 2.0, text=("y" if m == "replication" else "x")) for m in CELLS]
    rows += [_row(4, m, 2.0, valid=(m != "double_parity")) for m in CELLS]  # invalid cell
    assert aggregate(rows)["rounds_used"] == [1]

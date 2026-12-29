"""Assemble the manuscript-v5 datasets from the TMC campaign (2026-12-03).

Only rows that RESULTS_MANIFEST.md marks "사용" (use) go in:
  - single failure, victim on-2, P in {4..32}, 5 repeats:
      Recompute / Petals / Mod. DejaVu  <- tmc1201/A_single_on2.jsonl
      KV-CARE k=1                       <- tmc1203/A_k1.jsonl          (streaming, 49b983c)
      KV-CARE k=2 (real double failure) <- tmc1203/C_k2_on2_ao2.jsonl  (streaming, 49b983c)
  - protection cost, 18 complete rounds <- tmc1204/steady_summary.json (da8d601)
  - Reconfigure, victim on-5, P in {4..32}, 2 repeats <- tmc1228/R_main.jsonl
    (the pilot trial is left out so every position has two)
Long-context rows (P >= 128) are excluded on
purpose: their use is undecided.

Writes experiments/results/tmc_v5/{recovery_single_on2,reconfigure,protection_cost}.json.
Every trial keeps a "source" field naming its file.
"""

from __future__ import annotations

import json
from pathlib import Path

from experiments.b1_ft_fleet import _linfit

RESULTS = Path(__file__).resolve().parent / "results"
OUT = RESULTS / "tmc_v5"

SINGLE = [
    ("tmc1201/A_single_on2.jsonl", {"full_replay", "surgical", "replicate"}),
    ("tmc1203/A_k1.jsonl", {"parity"}),
    ("tmc1203/C_k2_on2_ao2.jsonl", {"raid6"}),
]


def main() -> None:
    OUT.mkdir(exist_ok=True)
    trials = []
    for rel, modes in SINGLE:
        for line in open(RESULTS / rel):
            if not line.strip():
                continue
            t = json.loads(line)
            if t.get("valid") and t["mode"] in modes and t["position"] <= 32:
                t["source"] = rel
                trials.append(t)
    fits = {}
    for mode in ("full_replay", "surgical", "replicate", "parity", "raid6"):
        pts = [(t["position"], t["ttr_seconds"]) for t in trials if t["mode"] == mode]
        f = _linfit([p for p, _ in pts], [y for _, y in pts])
        fits[mode] = {**f, "n_points": len(pts)}
    (OUT / "recovery_single_on2.json").write_text(json.dumps(
        {"sources": [s for s, _ in SINGLE], "trials": trials, "fits": fits}, indent=1))

    rel = "tmc1228/R_main.jsonl"
    rows = [{**json.loads(line), "source": rel} for line in open(RESULTS / rel) if line.strip()]
    rows = [t for t in rows if t["valid"]]
    f = _linfit([t["position"] for t in rows], [t["ttr_seconds"] for t in rows])
    fits["reactive_replacement"] = {**f, "n_points": len(rows)}
    (OUT / "reconfigure.json").write_text(json.dumps(
        {"source": rel, "trials": rows, "fit": fits["reactive_replacement"]}, indent=1))

    agg = json.load(open(RESULTS / "tmc1204/steady_summary.json"))["aggregate"]
    out = {}
    for mode, a in agg["modes"].items():
        out[mode] = {
            "n_rounds": a["n_rounds"],
            "throughput_delta_vs_off_pct_mean": a["delta_tput_vs_off_pct_mean"],
            "throughput_delta_vs_off_pct_ci95": a["delta_tput_vs_off_pct_ci95"],
            "tbt_p50_delta_vs_off_pct_mean": a["delta_tbt_p50_vs_off_pct_mean"],
            "tbt_p50_delta_vs_off_pct_ci95": a["delta_tbt_p50_vs_off_pct_ci95"],
        }
    (OUT / "protection_cost.json").write_text(json.dumps(
        {"source": "tmc1204/steady_summary.json", "rounds_used": agg["rounds_used"],
         "aggregate": out}, indent=1))
    for m, f in fits.items():
        print(f"{m:11s} n={f['n_points']:2d}  {f['intercept']*1e3:6.0f} ± {f['intercept_se']*1e3:3.0f} ms"
              f"  + {f['slope']*1e3:6.1f} ± {f['slope_se']*1e3:4.1f} ms/pos")
    print("wrote", OUT)


if __name__ == "__main__":
    main()

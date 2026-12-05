import json

from experiments.b1_ft_fleet import read_solve_stats


def test_read_solve_stats(tmp_path):
    p = tmp_path / "stats.json"
    assert read_solve_stats(0, p) is None  # missing file
    p.write_text(json.dumps({"timestamp_ns": 100, "phase_ms": {"scheduler_solve": 5.0},
                             "placement": [{"device": "on-1"}]}))
    assert read_solve_stats(200, p) is None  # stale: written before the reconfigure
    got = read_solve_stats(50, p)
    assert got["phase_ms"]["scheduler_solve"] == 5.0
    assert got["placement"] == [{"device": "on-1"}]

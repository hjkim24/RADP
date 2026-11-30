"""Worker fault hook: the "exit" action (real second victim for k=2 trials)."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

import radp.worker.server as ws


def _req(pos: int) -> SimpleNamespace:
    return SimpleNamespace(start_layer=19, end_layer=25, position=pos)


@pytest.fixture
def spec(tmp_path, monkeypatch):
    path = tmp_path / "fault.json"
    monkeypatch.setattr(ws, "_FAULT_SPEC_PATH", str(path))
    monkeypatch.setenv("RADP_FAULT_INJECTION", "1")

    def write(**kw):
        path.write_text(json.dumps({"start": 19, "end": 25, **kw}))
        return path
    return write


def test_raise_hook_ignores_exit_spec(spec) -> None:
    path = spec(position=7, action="exit")
    ws._maybe_inject_fault(None, _req(7), replay_only=False, mirror_future=None)
    assert path.exists()  # not consumed by the raise hook


def test_raise_spec_still_raises(spec) -> None:
    spec(position=7)  # no action = legacy raise
    with pytest.raises(RuntimeError):
        ws._maybe_inject_fault(None, _req(7), replay_only=False, mirror_future=None)


def test_armed_exit_matches_only_its_position(spec, monkeypatch) -> None:
    spec(position=7, action="exit")
    assert ws._armed_exit(_req(7), replay_only=False)
    assert not ws._armed_exit(_req(8), replay_only=False)
    assert not ws._armed_exit(_req(7), replay_only=True)
    monkeypatch.delenv("RADP_FAULT_INJECTION")
    assert not ws._armed_exit(_req(7), replay_only=False)


def test_exit_drains_pushes_then_exits(spec, monkeypatch) -> None:
    path = spec(position=7, action="exit")
    order: list[str] = []
    done = threading.Event()

    class Disp:
        def drain(self, timeout: float) -> None:
            order.append("drain")

    def fake_exit(code: int) -> None:
        order.append(f"exit{code}")
        done.set()

    monkeypatch.setattr(ws.os, "_exit", fake_exit)
    ws._exit_after_pushes(Disp())
    assert done.wait(5.0)
    assert order == ["drain", "exit1"]
    assert not path.exists()  # fired once

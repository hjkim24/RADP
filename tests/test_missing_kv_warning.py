"""KV-CARE and Modified DejaVu need every non-head worker to ship its KV
(worker env RADP_PARITY=1). Without it recovery silently falls back to
Petals-style replay, so the gateway must name the workers that never shipped."""

from __future__ import annotations

import logging

import pytest

from radp.common.types import DeviceId, LayerIdx, RequestId, Stage
from radp.coordinator.gateway import RequestGateway, _RequestState

RID = RequestId(1)


def _gw(mode: str) -> RequestGateway:
    placement = [
        Stage(LayerIdx(1), LayerIdx(4), DeviceId("w-head")),
        Stage(LayerIdx(5), LayerIdx(8), DeviceId("w-mid")),
        Stage(LayerIdx(9), LayerIdx(12), DeviceId("w-tail")),
    ]
    gw = RequestGateway(
        placement=placement, recovery={},
        worker_addresses={s.device: f"{s.device}:1" for s in placement},
        model_id="facebook/opt-125m", recovery_mode=mode,
    )
    gw._dead = {s.device for s in placement}  # no EvictRequest RPCs in this test
    return gw


def _finish_request(gw: RequestGateway, caplog, *, tokens: int = 3) -> str:
    gw._requests[RID] = _RequestState(past_length=4, generated_token_ids=[7] * tokens)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="radp.coordinator.gateway"):
        gw._evict_everywhere(RID)
    return "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("mode", ["parity", "replicate"])
def test_warns_and_names_every_silent_worker(mode, caplog) -> None:
    msg = _finish_request(_gw(mode), caplog)
    assert "RADP_PARITY" in msg and "w-mid" in msg and "w-tail" in msg
    assert "w-head" not in msg  # the head never ships KV by design


def test_names_only_the_worker_that_did_not_ship(caplog) -> None:
    gw = _gw("parity")
    gw.record_kv(RID, 5, 8, 0, b"\x01\x02")
    msg = _finish_request(gw, caplog)
    assert "w-tail" in msg and "w-mid" not in msg


def test_silent_when_all_ship_or_mode_needs_no_kv(caplog) -> None:
    gw = _gw("parity")
    gw.record_kv(RID, 5, 8, 0, b"\x01\x02")
    gw.record_kv(RID, 9, 12, 0, b"\x01\x02")
    assert _finish_request(gw, caplog) == ""
    assert _finish_request(_gw("surgical"), caplog) == ""


def test_silent_when_request_died_before_decoding(caplog) -> None:
    # Pushes are asynchronous; a request that never decoded proves nothing.
    assert _finish_request(_gw("parity"), caplog, tokens=1) == ""

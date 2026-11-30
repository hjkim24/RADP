"""A second, downstream victim surfaces during single-parity recovery.

In a sync chain the request stops at the first victim, so the coordinator only
learns of it. When recovery then pulls KV from the "survivors", a second dead
stage does not answer FetchKV. Under k=2 that must escalate to the P+Q double
reconstruction; under k=1, or for an error that is not "worker gone", it must
keep the safe surgical fallback.
"""

from __future__ import annotations

import grpc
import pytest

from radp.common.types import DeviceId, LayerIdx, RequestId, Stage
from radp.coordinator.gateway import RequestGateway

MODEL = "facebook/opt-125m"


class _RpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode) -> None:
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code


def _gateway(parity_k: int) -> RequestGateway:
    ids = ["h", "a", "b", "c"]
    return RequestGateway(
        placement=[Stage(LayerIdx(1), LayerIdx(4), DeviceId("h")),
                   Stage(LayerIdx(5), LayerIdx(6), DeviceId("a")),
                   Stage(LayerIdx(7), LayerIdx(8), DeviceId("b")),
                   Stage(LayerIdx(9), LayerIdx(12), DeviceId("c"))],
        recovery={DeviceId("h"): DeviceId("a"), DeviceId("a"): DeviceId("c"),
                  DeviceId("b"): DeviceId("h"), DeviceId("c"): DeviceId("h")},
        worker_addresses={DeviceId(i): "localhost:0" for i in ids},
        model_id=MODEL, recovery_mode="parity", parity_k=parity_k,
    )


def _run(gw: RequestGateway, code: grpc.StatusCode) -> dict:
    """First victim `a` is known from the chain error; `b` fails FetchKV."""
    calls: dict = {}
    gw._attribute_chain_failure = lambda hs, err: gw.placement[1]

    def fetch(rid, stage, pos):
        if stage.device == DeviceId("b"):
            raise _RpcError(code)
        raise AssertionError("only b should be fetched before escalation")

    gw._fetch_stage_kv = fetch
    gw._recover_parity_double = lambda rid, hs, err, pos, dead: calls.setdefault(
        "double", sorted(int(s.start_layer) for s in dead)) and ("stage", "resp")
    gw._recover_surgical = lambda *a, **k: calls.setdefault("surgical", True)
    gw._recover_parity(RequestId(1), gw.placement[0], error=None, current_position=5)
    return calls


@pytest.mark.parametrize("code", [grpc.StatusCode.UNAVAILABLE,
                                  grpc.StatusCode.DEADLINE_EXCEEDED])
def test_k2_unreachable_survivor_escalates_to_double(code: grpc.StatusCode) -> None:
    gw = _gateway(parity_k=2)
    calls = _run(gw, code)
    assert calls.get("double") == [5, 7], calls
    assert "surgical" not in calls
    assert DeviceId("b") in gw._dead


def test_k1_unreachable_survivor_stays_surgical() -> None:
    calls = _run(_gateway(parity_k=1), grpc.StatusCode.UNAVAILABLE)
    assert calls == {"surgical": True}


def test_k2_other_fetch_error_stays_surgical() -> None:
    calls = _run(_gateway(parity_k=2), grpc.StatusCode.INVALID_ARGUMENT)
    assert calls == {"surgical": True}

"""Chain wiring for in-process integration tests.

Workers forward activations to their successor themselves (SetNextHop);
CoordinatorServer.deploy wires that chain, but tests that call load_stage
directly must do it too, or only the head stage runs.
"""

from __future__ import annotations

from radp.common.protocol import WorkerClient
from radp.common.types import DeviceId, Placement


def wire_chain(addrs: dict[DeviceId, str], placement: Placement) -> None:
    """Point each stage at the next one; clear the tail (mirrors deploy)."""
    for stage, nxt in zip(placement, [*placement[1:], None]):
        with WorkerClient(addrs[stage.device]) as client:
            client.set_next_hop(
                my_start=int(stage.start_layer),
                my_end=int(stage.end_layer),
                next_address=addrs[nxt.device] if nxt else "",
                next_start=int(nxt.start_layer) if nxt else 0,
                next_end=int(nxt.end_layer) if nxt else 0,
            )

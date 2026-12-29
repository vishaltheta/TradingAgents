from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from risk.oms_lifecycle import (
    InvalidOrderTransition,
    OmsOrder,
    OrderState,
    SandboxGuardError,
    assert_sandbox_endpoint,
    map_exit_code,
)


def dispatch_sandbox_order(
    order: OmsOrder,
    *,
    broker: str,
    base_url: str,
    submit_fn: Callable[[OmsOrder], dict[str, Any]],
) -> int:
    paper_enabled = os.environ.get("ENABLE_PAPER_EXEC", "0") == "1"
    try:
        assert_sandbox_endpoint(broker, base_url, paper_enabled=paper_enabled)
    except SandboxGuardError:
        return map_exit_code(
            config_or_safety_error=True,
            rejected_or_partial_unfilled=False,
            states=[order.state],
        )

    order.transition(OrderState.ROUTED, reason="sandbox_dispatch")
    try:
        event = submit_fn(order)
        target = OrderState(event["state"])
        if "filled_qty" in event:
            order.filled_qty = float(event["filled_qty"])
        order.transition(target, reason=event.get("reason", "broker_ack"))
    except InvalidOrderTransition:
        order.transition(OrderState.REJECTED, reason="invalid_transition_guard")

    return map_exit_code(
        config_or_safety_error=False,
        rejected_or_partial_unfilled=False,
        states=[order.state],
    )

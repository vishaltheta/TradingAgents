from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum


class OrderState(str, Enum):
    CREATED = "CREATED"
    ROUTED = "ROUTED"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


ALLOWED_TRANSITIONS: dict[OrderState, set[OrderState]] = {
    OrderState.CREATED: {OrderState.ROUTED, OrderState.REJECTED, OrderState.CANCELLED},
    OrderState.ROUTED: {OrderState.PARTIAL, OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED},
    OrderState.PARTIAL: {OrderState.PARTIAL, OrderState.FILLED, OrderState.CANCELLED},
    OrderState.FILLED: set(),
    OrderState.CANCELLED: set(),
    OrderState.REJECTED: set(),
}


class InvalidOrderTransition(ValueError):
    pass


class SandboxGuardError(RuntimeError):
    pass


@dataclass
class OmsOrder:
    client_order_id: str
    broker: str
    symbol: str
    qty: float
    filled_qty: float = 0.0
    state: OrderState = OrderState.CREATED
    history: list[tuple[str, str]] = field(default_factory=list)

    def transition(self, target: OrderState, *, reason: str = "") -> OrderState:
        if target == self.state:
            return self.state  # idempotent replay
        allowed = ALLOWED_TRANSITIONS[self.state]
        if target not in allowed:
            raise InvalidOrderTransition(
                f"{self.client_order_id}: {self.state.value} -> {target.value} not allowed"
            )
        if target == OrderState.FILLED and self.filled_qty <= 0:
            self.filled_qty = self.qty
        self.state = target
        self.history.append((target.value, reason))
        return self.state


def assert_sandbox_endpoint(broker: str, base_url: str, *, paper_enabled: bool) -> None:
    url = base_url.lower().strip()
    if broker.lower() == "alpaca" and "paper-api.alpaca.markets" not in url:
        raise SandboxGuardError(f"Refusing non-sandbox Alpaca endpoint: {base_url}")
    if broker.lower() == "ibkr" and ("live" in url or ":7496" in url or ":4001" in url):
        raise SandboxGuardError(f"Refusing live IBKR endpoint: {base_url}")
    if not paper_enabled:
        raise SandboxGuardError("ENABLE_PAPER_EXEC is 0; broker dispatch must stay in shadow/blocked mode")


def map_exit_code(
    *,
    config_or_safety_error: bool,
    rejected_or_partial_unfilled: bool,
    states: Iterable[OrderState],
) -> int:
    if config_or_safety_error:
        return 2
    state_set = set(states)
    if rejected_or_partial_unfilled or (state_set & {OrderState.REJECTED, OrderState.PARTIAL}):
        return 1
    return 0

from __future__ import annotations

import pytest


def test_oms_happy_and_partial_lifecycle() -> None:
    from risk.oms_lifecycle import OmsOrder, OrderState  # adjust import to your module

    order = OmsOrder(client_order_id="cid-1", broker="alpaca", symbol="AAPL", qty=10)
    assert order.state == OrderState.CREATED
    assert order.transition(OrderState.ROUTED) == OrderState.ROUTED
    order.filled_qty = 4
    assert order.transition(OrderState.PARTIAL) == OrderState.PARTIAL
    assert order.transition(OrderState.PARTIAL) == OrderState.PARTIAL  # idempotent
    order.filled_qty = 10
    assert order.transition(OrderState.FILLED) == OrderState.FILLED


def test_terminal_states_block_transitions() -> None:
    from risk.oms_lifecycle import InvalidOrderTransition, OmsOrder, OrderState

    for terminal in (OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED):
        order = OmsOrder(client_order_id=f"cid-{terminal.value}", broker="ibkr", symbol="MSFT", qty=5)
        order.state = terminal
        with pytest.raises(InvalidOrderTransition):
            order.transition(OrderState.ROUTED)


def test_sandbox_endpoint_blocks_live_targets() -> None:
    from risk.oms_lifecycle import SandboxGuardError, assert_sandbox_endpoint

    with pytest.raises(SandboxGuardError):
        assert_sandbox_endpoint("alpaca", "https://api.alpaca.markets", paper_enabled=True)
    with pytest.raises(SandboxGuardError):
        assert_sandbox_endpoint("ibkr", "tcp://127.0.0.1:7496", paper_enabled=True)
    with pytest.raises(SandboxGuardError):
        assert_sandbox_endpoint("alpaca", "https://paper-api.alpaca.markets", paper_enabled=False)


def test_exit_code_assertions_0_1_2() -> None:
    from risk.oms_lifecycle import OrderState, map_exit_code

    assert map_exit_code(config_or_safety_error=False, rejected_or_partial_unfilled=False, states=[OrderState.FILLED]) == 0
    assert map_exit_code(config_or_safety_error=False, rejected_or_partial_unfilled=False, states=[OrderState.REJECTED]) == 1
    assert map_exit_code(config_or_safety_error=True, rejected_or_partial_unfilled=False, states=[OrderState.CREATED]) == 2
def test_idempotent_replay_does_not_duplicate_history() -> None:
    from risk.oms_lifecycle import OmsOrder, OrderState

    order = OmsOrder(client_order_id="cid-idem", broker="alpaca", symbol="AAPL", qty=10)
    order.transition(OrderState.ROUTED, reason="submit")
    history_len = len(order.history)

    assert order.transition(OrderState.ROUTED, reason="duplicate_ack") == OrderState.ROUTED
    assert len(order.history) == history_len


def test_partial_fill_boundaries_and_cancel_reject_races() -> None:
    from risk.oms_lifecycle import InvalidOrderTransition, OmsOrder, OrderState

    # Partial -> Partial -> FILLED (zero/fractional boundary)
    order = OmsOrder(client_order_id="cid-partial", broker="ibkr", symbol="MSFT", qty=10.0)
    order.transition(OrderState.ROUTED, reason="routed")
    order.filled_qty = 0.0
    assert order.transition(OrderState.PARTIAL, reason="zero_fill_event") == OrderState.PARTIAL

    order.filled_qty = 9.999
    assert order.transition(OrderState.PARTIAL, reason="near_full") == OrderState.PARTIAL

    order.filled_qty = 10.0
    assert order.transition(OrderState.FILLED, reason="complete") == OrderState.FILLED

    # Late reject after fill must fail closed
    with pytest.raises(InvalidOrderTransition):
        order.transition(OrderState.REJECTED, reason="late_reject")

    # Cancelled order cannot transition to PARTIAL or FILLED
    cancelled = OmsOrder(client_order_id="cid-cancel", broker="alpaca", symbol="NVDA", qty=5)
    cancelled.transition(OrderState.ROUTED)
    cancelled.transition(OrderState.CANCELLED, reason="user_cancel")
    for target in (OrderState.PARTIAL, OrderState.FILLED, OrderState.ROUTED):
        with pytest.raises(InvalidOrderTransition):
            cancelled.transition(target, reason="race")

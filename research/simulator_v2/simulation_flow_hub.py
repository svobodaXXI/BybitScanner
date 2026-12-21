"""Single-symbol SIMULATION-only passive hub; no network or order authority."""
from dataclasses import dataclass

from research.simulator_v2.causal_ingress import CausalIngress


@dataclass(eq=False)
class _Context:
    symbol: str
    lease: object
    impulse_observation: object
    trades_subscription_state: str = "SUBSCRIBED"
    trade_bootstrap_complete: bool = True


class SimulationFlowHub:
    flow_only_capacity = 1

    def __init__(self, ingress: CausalIngress):
        self._ingress = ingress
        self._context = None
        self._box_handoff = None

    def list_contexts(self):
        return ()  # No protected/full market context is modeled here.

    def list_flow_contexts(self):
        return (self._context,) if self._context is not None else ()

    def subscribe_flow_only(self, symbol, *, capture_book=False):
        if symbol != self._ingress.symbol:
            return None
        if self._context is None:
            lease = self._ingress.open_subscription()
            self._context = _Context(symbol, lease, self._ingress._lease_tape)
        if capture_book:
            self.promote_flow_research_book(self._context)
        return self._context

    def promote_flow_research_book(self, context, *, rolling=False):
        return (context is not None and context is self._context
                and self._ingress.promote_subscription(context.lease))

    def private_passive_wedge_snapshot(self, context):
        if context is None or context is not self._context:
            return None
        return self._ingress.subscription_snapshot(context.lease)

    def release_flow_only(self, symbol):
        context = self._context
        if context is None or context.symbol != symbol:
            return False
        if self._box_handoff is not None:
            pinned, expires = self._box_handoff
            if pinned is context and self._ingress.clock_ms() <= expires:
                return False
            self._box_handoff = None
        if not self._ingress.close_subscription(context.lease):
            return False
        context.trades_subscription_state = "NOT_SUBSCRIBED"
        context.trade_bootstrap_complete = False
        context.impulse_observation.mark_gap()
        self._context = None
        self._box_handoff = None
        return True

    def retire_unproven_flow_only(self, context):
        return (context is not None and context is self._context
                and self.release_flow_only(context.symbol))

    def begin_passive_liquidation_capture(self, context, lease):
        return False

    def end_passive_liquidation_capture(self, context, lease):
        return False

    def private_liquidation_snapshot(self, context, lease, **kwargs):
        return None

    def retain_box_flow_for_promotion(self, context, *, expires_at_ms):
        now = self._ingress.clock_ms()
        if (
            context is None
            or context is not self._context
            or type(expires_at_ms) is not int
            or expires_at_ms < now
            or self.private_passive_wedge_snapshot(context) is None
            or self._box_handoff is not None
        ):
            return False
        self._box_handoff = (context, expires_at_ms)
        return True

    def release_box_flow_handoff(self, context):
        if self._box_handoff is not None and self._box_handoff[0] is context:
            self._box_handoff = None

"""Only this module submits/cancels orders; admission always passes risk.py."""

import json
import uuid

from .client import APIError, Client, segment
from .config import Settings
from .journal import Journal
from .models import OrderIntent, Snapshot, parse_time, usd, utcnow
from .risk import RiskManager, RiskRejected


def scope_for(settings: Settings, live: bool) -> str:
    # Key rotation/host aliases must not reset the loss latch or reservations.
    return f"{settings.kalshi_env}-{'live' if settings.write_allowed(live) else 'dry'}"


class Broker:
    def __init__(self, client: Client, journal: Journal, risk: RiskManager, *, live=False):
        self._client = client
        self._journal = journal
        self._risk = risk
        self._live_requested = live

    @property
    def live(self):
        return self._client.settings.write_allowed(self._live_requested)

    def snapshot(self):
        if self._client.has_credentials:
            snapshot = self._client.snapshot()
            if self.live and self._journal.get("governor") is None and snapshot.tickers:
                raise RiskRejected("First live observation requires a flat dedicated account")
            return snapshot
        if self.live:
            raise APIError("Live mode requires credentials")
        bankroll = self._client.settings.bankroll_usd
        return Snapshot(cash=bankroll, equity=bankroll, exposure=usd(0), observed_at=utcnow())

    def submit(self, intent: OrderIntent):
        intent = OrderIntent.model_validate(intent.model_dump(warnings=False))
        attempt = {"stage": "preflight", "client_order_id": ""}
        try:
            return self._submit(intent, attempt)
        except Exception as exc:
            # APIError/RiskRejected messages are locally generated and sanitized.
            # Never persist arbitrary exception text (server/config/key contents).
            reason = str(exc) if isinstance(exc, (APIError, RiskRejected)) else "Operation failed safely"
            self._journal.record("attempt:" + uuid.uuid4().hex,
                                 "rejected" if isinstance(exc, RiskRejected) else "failed",
                                 order_id=attempt["client_order_id"], **self._details(intent),
                                 reason=json.dumps({**attempt, "error_type": type(exc).__name__, "reason": reason}))
            raise

    def _submit(self, intent, attempt):
        # Neither settings nor account state are supplied by a strategy.
        if self.live:
            attempt["stage"] = "reconcile"
            self.reconcile()
            verification_started = utcnow()
            attempt["stage"] = "verify_market"
            self._client.verify_market(intent)
        attempt["stage"] = "snapshot"
        snapshot = self.snapshot()
        if self.live and (utcnow() - verification_started).total_seconds() > 15:
            raise RiskRejected("Market/account verification took too long; try a fresh cycle")
        attempt["stage"] = "risk_check"
        cost = self._risk.check(intent, snapshot)
        client_id = "kb-" + uuid.uuid4().hex
        attempt.update(stage="reserve", client_order_id=client_id)
        self._journal.reserve(client_id, intent, cost, "pending" if self.live else "dry_run")
        self._journal.record(client_id + ":intent", "intent" if self.live else "dry_run",
                             order_id=client_id, **self._details(intent), cost=cost, reason=intent.reason)
        if not self.live:
            return {"mode": "dry_run", "ticker": intent.ticker, "reserved_usd": str(cost)}
        # STOP might have appeared during disk IO. No new order is sent in that case.
        if self._risk.stop_path.exists():
            self._journal.update_intent(client_id, "blocked", release=True)
            raise RiskRejected("STOP file exists")
        payload = {"ticker": intent.ticker, "client_order_id": client_id,
                   "side": "bid" if intent.side == "yes" else "ask",
                   "count": f"{intent.qty:.2f}",
                   "price": f"{intent.price if intent.side == 'yes' else 1 - intent.price:.4f}",
                   "time_in_force": "immediate_or_cancel",
                   "self_trade_prevention_type": "taker_at_cross", "subaccount": 0,
                   "cancel_order_on_pause": True}
        attempt["stage"] = "submit_order"
        try:
            result = self._client._request("POST", "/portfolio/events/orders", auth=True, body=payload)
        except APIError as exc:
            # Even a server error can follow acceptance. Never retry any write.
            self._journal.record(client_id + ":unknown", "unknown", order_id=client_id,
                                 **self._details(intent), cost=cost,
                                 reason=f"Submission outcome unknown; {exc}; reconcile before new orders")
            raise APIError(f"Order outcome unknown; durable reservation retained; {exc}", exc.status) from None
        attempt["stage"] = "order_response"
        try:
            order_id = result["order_id"]
            fill_count = usd(result["fill_count"])
            remaining = usd(result["remaining_count"])
            if not isinstance(order_id, str) or not order_id or not 0 <= fill_count <= intent.qty or remaining != 0:
                raise ValueError()
            self._journal.record(client_id + ":placed", "placed", order_id=order_id,
                                 **self._details(intent), cost=intent.notional, reason=intent.reason)
            if fill_count:
                average = usd(result["average_fill_price"])
                price = average if intent.side == "yes" else 1 - average
                fee = usd(result["average_fee_paid"]) * fill_count
                if not 0 < price < 1 or fee < 0:
                    raise ValueError()
                self._journal.record(order_id + ":fill_ack", "fill_ack", order_id=order_id,
                                     ticker=intent.ticker, side=intent.side, price=price, qty=fill_count,
                                     cost=price * fill_count, fee=fee,
                                     reason="Immediate fill acknowledgment; canonical fill rows follow reconciliation")
            if fill_count < intent.qty:
                self._journal.record(order_id + ":cancelled", "cancelled", order_id=order_id,
                                     **self._details(intent, qty=intent.qty - fill_count),
                                     cost=intent.price * (intent.qty - fill_count),
                                     reason="IOC unfilled remainder cancelled by exchange")
            self._journal.update_intent(client_id, "accepted", order_id, release=fill_count == 0)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            raise APIError("Unrecognized order response; reservation retained for reconciliation") from None
        return {"mode": "live", "order_id": order_id, "filled_qty": str(fill_count)}

    @staticmethod
    def _details(intent, qty=None):
        return {"ticker": intent.ticker, "side": intent.side, "price": intent.price,
                "qty": intent.qty if qty is None else qty}

    def reconcile(self):
        if not self._client.has_credentials or not self.live:
            return
        rows = self._journal.intents()
        if not rows:
            return
        orders = self._client.orders()
        by_client = {o.get("client_order_id"): o for o in orders}
        if any(r["client_id"] not in by_client for r in rows):
            oldest = int(min(parse_time(r["created_at"]) for r in rows).timestamp())
            archived = self._client.pages("/historical/orders", "orders", auth=True,
                                          params={"subaccount": 0, "min_ts": oldest})
            orders = archived + orders
            by_client = {o.get("client_order_id"): o for o in orders}
        for row in rows:
            if row["status"] not in {"pending", "accepted"}:
                continue
            order = by_client.get(row["client_id"])
            if order is None:
                # Missing from eventual-consistency reads does not mean rejected.
                continue
            intent = OrderIntent.model_validate_json(row["intent"])
            if order["ticker"] != intent.ticker or order["outcome_side"] != intent.side:
                raise APIError("Order reconciliation identity mismatch")
            order_id = order["order_id"]
            filled = usd(order["fill_count_fp"])
            remaining = usd(order["remaining_count_fp"])
            initial = usd(order["initial_count_fp"])
            if initial != intent.qty or not 0 <= filled <= initial or remaining < 0:
                raise APIError("Order reconciliation count mismatch")
            self._journal.record(row["client_id"] + ":placed", "placed", order_id=order_id,
                                 timestamp=order.get("created_time"), **self._details(intent),
                                 cost=intent.notional, reason=intent.reason)
            terminal = order["status"] in {"executed", "canceled"} and remaining == 0
            if terminal and filled < intent.qty:
                self._journal.record(order_id + ":cancelled", "cancelled", order_id=order_id,
                                     **self._details(intent, qty=intent.qty - filled),
                                     cost=intent.price * (intent.qty - filled), reason="Exchange confirmed cancellation")
            if terminal:
                self._journal.update_intent(row["client_id"], "accepted", order_id, release=filled == 0)
            # A supposedly IOC order still resting is unexpected. Block further
            # submissions until its terminal state is confirmed or cancel-all runs.
        known = {r["order_id"]: r for r in self._journal.intents() if r["order_id"]}
        fills = self._client.pages("/portfolio/fills", "fills", auth=True, params={"subaccount": 0})
        counts = {}
        for fill in fills:
            counts[fill["order_id"]] = counts.get(fill["order_id"], usd(0)) + usd(fill["count_fp"])
        if any(o["order_id"] in known and usd(o["fill_count_fp"]) > counts.get(o["order_id"], usd(0)) for o in orders):
            oldest = int(min(parse_time(r["created_at"]) for r in rows).timestamp())
            fills += self._client.pages("/historical/fills", "fills", auth=True,
                                         params={"subaccount": 0, "min_ts": oldest})
        for fill in fills:
            if fill["order_id"] not in known:
                continue
            row = known[fill["order_id"]]
            intent = OrderIntent.model_validate_json(row["intent"])
            side = fill["outcome_side"]
            if side != intent.side or fill["ticker"] != intent.ticker:
                raise APIError("Fill reconciliation identity mismatch")
            price, qty, fee = usd(fill[side + "_price_dollars"]), usd(fill["count_fp"]), usd(fill["fee_cost"])
            if not 0 < price < 1 or qty <= 0 or fee < 0:
                raise APIError("Invalid fill data")
            self._journal.record("fill:" + fill["fill_id"], "filled", timestamp=fill["created_time"],
                                 order_id=fill["order_id"], ticker=intent.ticker, side=side,
                                 price=price, qty=qty, cost=price * qty, fee=fee, reason=intent.reason)
        settlements = self._client.pages("/portfolio/settlements", "settlements", auth=True,
                                         params={"subaccount": 0})
        for settlement in settlements:
            matching = [r for r in self._journal.intents() if r["ticker"] == settlement["ticker"]
                        and parse_time(r["created_at"]) <= parse_time(settlement["settled_time"])]
            if not matching:
                continue
            basis = usd(settlement["yes_total_cost_dollars"]) + usd(settlement["no_total_cost_dollars"])
            revenue, fee = usd(settlement["revenue"]) / 100, usd(settlement["fee_cost"])
            qty = usd(settlement["yes_count_fp"]) + usd(settlement["no_count_fp"])
            self._journal.record("closed:" + settlement["ticker"],
                                 "closed", timestamp=settlement["settled_time"], ticker=settlement["ticker"],
                                 side="settlement", price=revenue / qty if qty else 0, qty=qty,
                                 cost=basis, fee=fee, pnl=revenue - basis - fee,
                                 reason="Exchange settlement; account-level ticker totals")
            for row in matching:
                self._journal.update_intent(row["client_id"], "closed", release=True)
        outstanding = [r for r in self._journal.intents() if usd(r["reserve"]) > 0 and r["status"] == "accepted"]
        if outstanding:
            # Archived settlements have a different shape: use historical position
            # realized P&L, never assume a disappeared position settled at zero.
            historical = self._client.pages("/historical/positions", "market_positions", auth=True,
                                             params={"subaccount": 0})
            for position in historical:
                matching = [r for r in outstanding if r["ticker"] == position["ticker"]
                            and parse_time(r["created_at"]) <= parse_time(position["last_updated_ts"])]
                if not matching:
                    continue
                fill_rows = self._journal.db.execute(
                    "SELECT qty FROM events WHERE scope=? AND ticker=? AND event='filled'",
                    (self._journal.scope, position["ticker"])).fetchall()
                qty = sum((usd(r["qty"]) for r in fill_rows), usd(0))
                if qty == 0:
                    raise APIError("Historical settlement lacks reconciled fills; reservation retained")
                cost = usd(position["total_traded_dollars"])
                gross_pnl = usd(position["realized_pnl_dollars"])
                fee = usd(position["fees_paid_dollars"])
                self._journal.record("closed:" + position["ticker"], "closed",
                                     timestamp=position["last_updated_ts"], ticker=position["ticker"],
                                     side="settlement", qty=qty, price=(cost + gross_pnl) / qty,
                                     cost=cost, fee=fee, pnl=gross_pnl - fee,
                                     reason="Archived settled position; account-level ticker totals")
                for row in matching:
                    self._journal.update_intent(row["client_id"], "closed", release=True)

    def cancel_all(self):
        orders = self._client.orders("resting")
        result = []
        for order in orders:
            order_id = order["order_id"]
            if not self.live:
                result.append({"order_id": order_id, "action": "would_cancel"})
                continue
            # Cancellation reduces risk and remains available when STOP/loss limits halt buys.
            side = order["outcome_side"]
            price = usd(order[side + "_price_dollars"])
            requested = usd(order["remaining_count_fp"])
            self._journal.record(order_id + ":cancel_requested", "cancel_requested", order_id=order_id,
                                 ticker=order["ticker"], side=side, price=price, qty=requested,
                                 cost=price * requested, reason="Operator requested cancellation")
            try:
                response = self._client._request("DELETE", "/portfolio/events/orders/" + segment(order_id),
                                                auth=True, params={"subaccount": 0, "market_ticker": order["ticker"]})
                qty = usd(response["reduced_by"])
                if qty < 0 or qty > requested:
                    raise ValueError()
            except (APIError, KeyError, ValueError, TypeError, ArithmeticError):
                self._journal.record(order_id + ":cancel_unknown", "unknown", order_id=order_id,
                                     ticker=order["ticker"], side=side, price=price, qty=requested,
                                     cost=price * requested, reason="Cancellation outcome unknown; verify exchange state")
                raise APIError("Cancellation outcome unknown; verify exchange state before retrying") from None
            self._journal.record(order_id + ":cancelled", "cancelled", order_id=order_id,
                                 ticker=order["ticker"], side=side, price=price, qty=qty, cost=price * qty,
                                 reason="Operator cancel-all request confirmed by exchange")
            result.append({"order_id": order_id, "action": "cancelled", "qty": str(qty)})
        return result

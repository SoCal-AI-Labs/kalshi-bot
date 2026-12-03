"""All admission limits live here. Strategies receive no execution capability."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from .config import Settings
from .journal import Journal
from .models import OrderIntent, Snapshot, usd, utcnow

# Direct member, quadratic taker fees with multiplier <= 1 only. With minimum
# fill size .01, at most 100 fills/contract: .0175 model + .0001 model rounding
# + .01 balance rounding < .03. Do not lower this bound via configuration.
FEE_RESERVE_PER_CONTRACT = Decimal("0.03")


class RiskRejected(RuntimeError):
    pass


def order_budget(intent: OrderIntent) -> Decimal:
    return intent.notional + FEE_RESERVE_PER_CONTRACT * intent.qty


class RiskManager:
    def __init__(self, settings: Settings, journal: Journal, stop_path: Path):
        self.settings = settings
        self.journal = journal
        self.stop_path = stop_path

    def observe(self, snapshot: Snapshot, now: datetime | None = None) -> dict:
        now = now or utcnow()
        if now.tzinfo is None or snapshot.observed_at.tzinfo is None:
            raise RiskRejected("Timezone missing from risk snapshot")
        age = (now - snapshot.observed_at).total_seconds()
        if age < -1 or age > 15:
            raise RiskRejected("Account snapshot is stale")
        today = now.astimezone(UTC).date().isoformat()
        state = self.journal.get("governor")
        equity = snapshot.equity
        if state is None:
            state = {"day": today, "start_equity": str(equity), "peak_equity": str(equity),
                     "last_equity": str(equity), "initial_equity": str(equity), "halted": False}
        else:
            # Missing/corrupt state fields raise; never silently reset a governor.
            datetime.fromisoformat(state["day"])
            if type(state["halted"]) is not bool:
                raise RiskRejected("Invalid governor state")
            for key in ("start_equity", "peak_equity", "last_equity", "initial_equity"):
                if usd(state[key]) < 0:
                    raise RiskRejected("Invalid governor equity")
            if state["day"] > today:
                raise RiskRejected("Clock moved backwards")
            if state["day"] != today:
                # Carry the last observation across midnight, so an overnight loss
                # cannot disappear into a freshly initialized baseline.
                state.update(day=today, start_equity=state["last_equity"], halted=False)
        state["peak_equity"] = str(max(usd(state["peak_equity"]), equity))
        daily_pnl = equity - usd(state["start_equity"])
        state["halted"] = state["halted"] or daily_pnl <= -self.settings.max_daily_loss_usd
        state.update(last_equity=str(equity), daily_pnl=str(daily_pnl))
        self.journal.set("governor", state)
        self.journal.set("snapshot", snapshot.model_dump(mode="json"))
        return state

    def check(self, intent: OrderIntent, snapshot: Snapshot, now=None) -> Decimal:
        # Revalidate even model_construct/model_copy values supplied by a plugin.
        intent = OrderIntent.model_validate(intent.model_dump(warnings=False))
        snapshot = Snapshot.model_validate(snapshot.model_dump(warnings=False))
        state = self.observe(snapshot, now)
        if self.stop_path.exists():
            raise RiskRejected("STOP file exists")
        if state["halted"]:
            raise RiskRejected("Daily loss limit latched until the next UTC day")
        if usd(state["peak_equity"]) - snapshot.equity >= self.settings.max_drawdown_usd:
            raise RiskRejected("Drawdown limit reached")
        if any(row["status"] == "pending" for row in self.journal.intents()):
            raise RiskRejected("Unresolved order submission; reconcile before new orders")
        cost = order_budget(intent)
        reserved, pending_tickers = self.journal.reservations()
        occupied = snapshot.tickers | pending_tickers
        if intent.ticker in occupied:
            raise RiskRejected("Already exposed to this market")
        if len(occupied) >= self.settings.max_open_positions:
            raise RiskRejected("Maximum open positions reached")
        if cost > self.settings.max_order_usd:
            raise RiskRejected("Per-order USD cap exceeded (including fee reserve)")
        total = snapshot.exposure + reserved + cost
        if total > min(self.settings.bankroll_usd, self.settings.max_total_exposure_usd):
            raise RiskRejected("Total exposure cap exceeded")
        # Deliberately stricter than buying-power checks: aggregate exposure must
        # also fit available cash. Existing holdings may be counted twice.
        if total > snapshot.cash:
            raise RiskRejected("Live account balance cap exceeded")
        return cost

"""Forecast-vs-ask strategy: transparent inputs, no implied forecasting skill."""

import json
from datetime import datetime
from typing import Protocol

from .config import Settings, local_path
from .models import OrderIntent, parse_time, usd
from .risk import FEE_RESERVE_PER_CONTRACT


class Strategy(Protocol):
    def propose(self, markets: list[dict], now: datetime) -> list[OrderIntent]: ...


class ForecastStrategy:
    def __init__(self, settings: Settings):
        self.settings = settings

    def propose(self, markets, now):
        path = local_path(self.settings.forecasts_path)
        forecasts = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        proposals = []
        for market in markets:
            try:
                ticker = market["ticker"]
                forecast = forecasts.get(ticker)
                if not forecast or market["status"] not in {"open", "active"} or market.get("market_type") != "binary":
                    continue
                hours = (parse_time(market["close_time"]) - now).total_seconds() / 3600
                age = (now - parse_time(forecast["as_of"])).total_seconds() / 3600
                if not (self.settings.min_minutes_to_expiry / 60 <= hours <= self.settings.max_hours_to_expiry):
                    continue
                if not 0 <= age <= self.settings.forecast_max_age_hours:
                    continue
                if usd(market["volume_24h_fp"]) < self.settings.min_volume:
                    continue
                fair_yes = usd(forecast["probability_yes"])
                if not 0 < fair_yes < 1:
                    continue
                choices = []
                for side, fair in (("yes", fair_yes), ("no", 1 - fair_yes)):
                    ask, bid = usd(market[side + "_ask_dollars"]), usd(market[side + "_bid_dollars"])
                    if not 0 < bid <= ask < 1 or ask - bid > self.settings.max_spread:
                        continue
                    edge = fair - ask - FEE_RESERVE_PER_CONTRACT
                    if edge >= self.settings.edge_threshold:
                        qty = int(self.settings.max_order_usd / (ask + FEE_RESERVE_PER_CONTRACT))
                        if qty:
                            choices.append((edge, OrderIntent(ticker=ticker, side=side, price=ask, qty=qty,
                                provider="manual", model_probability=fair, edge=edge,
                                reason=f"provider=manual; forecast={fair}; ask={ask}; fee reserve=0.03; net edge={edge}")))
                if choices:
                    proposals.append(max(choices, key=lambda x: x[0]))
            except (KeyError, ValueError, TypeError, ArithmeticError):
                # Missing/invalid/stale inputs imply abstention, never an invented price.
                continue
        return [intent for _, intent in sorted(proposals, key=lambda x: x[0], reverse=True)]

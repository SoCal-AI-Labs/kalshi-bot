"""Automatic probability providers behind the same Strategy.propose interface."""

import math
import re
from datetime import datetime
from decimal import Decimal
from statistics import NormalDist

from .config import Settings
from .models import OrderIntent, parse_time, usd
from .public_prices import PublicPrices
from .risk import FEE_RESERVE_PER_CONTRACT
from .strategy import ForecastStrategy

SERIES = {"KXBTC": "BTC", "KXBTCD": "BTC", "KXETH": "ETH", "KXETHD": "ETH"}


def eligible(market, settings, now):
    hours = (parse_time(market["close_time"]) - now).total_seconds() / 3600
    return (market["status"] in {"active", "open"} and market["market_type"] == "binary"
            and settings.min_minutes_to_expiry / 60 <= hours <= settings.max_hours_to_expiry
            and usd(market["volume_24h_fp"]) >= settings.min_volume)


def quote(market, side, max_spread):
    bid, ask = (usd(market[side + "_" + field + "_dollars"]) for field in ("bid", "ask"))
    if not 0 < bid <= ask < 1 or ask - bid > max_spread:
        raise ValueError("Invalid or wide quote")
    return bid, ask


def contract(market):
    """Allowlisted terminal USD contracts only; numeric fields AND rules must agree.

    Unknown series, rules, rounding, barriers, custom/functional strikes, or
    contradictions abstain. No strike or direction is guessed from ticker digits.
    """
    if any(not isinstance(market.get(field), str) for field in ("ticker", "event_ticker", "title", "rules_primary")):
        raise ValueError("Missing contract text")
    series = market["ticker"].split("-")[0]
    asset = SERIES[series]
    if market["event_ticker"].split("-")[0] != series:
        raise ValueError("Series mismatch")
    name, index = ("Bitcoin", "BRTI") if asset == "BTC" else ("Ethereum", "ERTI")
    if name.lower() not in market["title"].lower():
        raise ValueError("Asset mismatch")
    if market.get("functional_strike") or market.get("mve_selected_legs"):
        raise ValueError("Unsupported contract")
    if market.get("custom_strike") not in (None, {}, {"round_digits": "2"}):
        raise ValueError("Unsupported rounding")
    rule = market["rules_primary"]
    prefix = (f"If the simple average of the sixty seconds of CF Benchmarks' {name} "
              f"Real-Time Index ({index}) before ")
    if not rule.startswith(prefix):
        raise ValueError("Unknown settlement rule")
    match = re.fullmatch(r".+? is (above|below|between) ([\d,.]+)(?:(?: and |-)([\d,.]+))? at .+?, then the market resolves to Yes\.", rule[len(prefix):])
    if not match:
        raise ValueError("Unknown payoff rule")
    direction, low, high = match.groups()
    low = usd(low.replace(",", ""))
    high = usd(high.replace(",", "")) if high else None
    kind = market["strike_type"]
    floor = usd(market["floor_strike"]) if market.get("floor_strike") is not None else None
    cap = usd(market["cap_strike"]) if market.get("cap_strike") is not None else None
    if kind == "greater" and direction == "above" and floor == low and cap is None and high is None:
        bounds = (floor, None)
    elif kind == "less" and direction == "below" and cap == low and floor is None and high is None:
        bounds = (None, cap)
    elif kind == "between" and direction == "between" and floor == low and cap == high and low < high:
        bounds = (floor, cap)
    else:
        raise ValueError("Strike/rules disagreement")
    if any(v <= 0 for v in bounds if v is not None):
        raise ValueError("Invalid strike")
    return asset, bounds


def probability(spot, sigma, seconds, bounds):
    # Zero arithmetic drift: log(S_T) ~ N(log(S_0)-sigma**2*T/2, sigma**2*T).
    width = sigma * math.sqrt(seconds)
    if not width > 0:
        raise ValueError("Invalid horizon/volatility")
    def cdf(strike):
        return NormalDist().cdf((math.log(float(strike) / spot) + width * width / 2) / width)
    floor, cap = bounds
    return (cdf(cap) if cap is not None else 1.0) - (cdf(floor) if floor is not None else 0.0)


def proposal(market, side, fair, ask, settings, provider, detail, small=False):
    fair = usd(fair).quantize(Decimal(".000001"))
    edge = fair - ask - FEE_RESERVE_PER_CONTRACT
    qty = min(1 if small else 10000, int(settings.max_order_usd / (ask + FEE_RESERVE_PER_CONTRACT)))
    if edge < settings.edge_threshold or qty < 1:
        return None
    return OrderIntent(ticker=market["ticker"], side=side, price=ask, qty=qty,
                       provider=provider, model_probability=fair, edge=edge,
                       reason=f"provider={provider}; probability={fair}; ask={ask}; net edge={edge}; {detail}")


class CryptoStrategy:
    def __init__(self, settings: Settings, prices: PublicPrices):
        self.settings, self.prices = settings, prices

    def forecast(self, market, now):
        asset, bounds = contract(market)
        history = self.prices.get(asset, now)
        if history is None:
            return None
        seconds = (parse_time(market["close_time"]) - now).total_seconds()
        # Model uncertainty: adverse 10bp spot basis, volatility sensitivity, 2pp haircut.
        values = [probability(history.spot * basis, history.sigma_per_sqrt_second * scale, seconds, bounds)
                  for basis in (.999, 1, 1.001) for scale in (.75, 1, 1.5)]
        fairs = {"yes": max(0, min(values) - .02), "no": max(0, 1 - max(values) - .02)}
        detail = (f"lognormal {asset}; spot={history.spot:.2f}; source={history.source}; "
                  f"closed candles={history.samples}; vol/basis stress and 0.02 haircut")
        return fairs, detail

    def propose(self, markets, now):
        result = []
        for market in markets:
            try:
                if not eligible(market, self.settings, now):
                    continue
                forecast = self.forecast(market, now)
                if forecast is None:
                    continue
                fairs, detail = forecast
                choices = []
                for side in ("yes", "no"):
                    try:
                        _, ask = quote(market, side, self.settings.max_spread)
                        value = proposal(market, side, fairs[side], ask, self.settings, "crypto", detail)
                        if value:
                            choices.append(value)
                    except (ValueError, ArithmeticError):
                        continue
                if choices:
                    result.append(max(choices, key=lambda p: p.edge))
            except (KeyError, ValueError, TypeError, ArithmeticError):
                continue
        return sorted(result, key=lambda p: p.edge, reverse=True)


class FavoriteStrategy:
    def __init__(self, settings: Settings, crypto: CryptoStrategy):
        self.settings, self.crypto = settings, crypto

    def propose(self, markets, now):
        result = []
        for market in markets:
            try:
                if not eligible(market, self.settings, now):
                    continue
                quotes = {s: quote(market, s, min(self.settings.max_spread, usd(".02"))) for s in ("yes", "no")}
                side = max(quotes, key=lambda s: quotes[s][1])
                bid, ask = quotes[side]
                if not usd(".85") <= ask <= usd(".96"):
                    continue
                # Price alone is not independent evidence of an edge. Use a conservative
                # market estimate unless a supported automatic model corroborates it.
                fair, detail = (bid + ask) / 2 - usd(".01"), "market midpoint less 0.01; no independent edge"
                try:
                    forecast = self.crypto.forecast(market, now)
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    forecast = None
                if forecast:
                    fairs, evidence = forecast
                    fair, detail = max(usd(0), usd(fairs[side]) - usd(".01")), "favorite; extra 0.01 haircut; " + evidence
                value = proposal(market, side, fair, ask, self.settings, "favorite", detail, small=True)
                if value:
                    result.append(value)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                continue
        return sorted(result, key=lambda p: p.edge, reverse=True)


class AutomaticStrategies:
    def __init__(self, settings: Settings, prices: PublicPrices):
        self.settings, self.prices = settings, prices
        crypto = CryptoStrategy(settings, prices)
        self.providers = {"crypto": crypto, "favorite": FavoriteStrategy(settings, crypto), "manual": ForecastStrategy(settings)}

    def propose(self, markets: list[dict], now: datetime) -> list[OrderIntent]:
        self.prices.reset()
        results = [p for name in self.settings.strategy_names for p in self.providers[name].propose(markets, now)]
        # A qualifying favorite keeps its one-contract size even if crypto also agrees.
        favorites = {p.ticker for p in results if p.provider == "favorite"}
        results = [p for p in results if p.provider == "favorite" or p.ticker not in favorites]
        return sorted(results, key=lambda p: p.edge or usd(0), reverse=True)

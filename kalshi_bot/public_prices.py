"""Credential-free spot and realized volatility. No execution capability."""

import math
import statistics
from dataclasses import dataclass
from datetime import datetime

import httpx

from .models import parse_time, usd

INTERVAL = 300


@dataclass(frozen=True)
class PriceHistory:
    spot: float
    sigma_per_sqrt_second: float
    source: str
    samples: int


def estimate(spot, candles, now: datetime, source: str) -> PriceHistory:
    spot = float(usd(spot))
    if not math.isfinite(spot) or spot <= 0:
        raise ValueError("Invalid spot")
    # Closed five-minute candles only, at most the latest 24 hours.
    cutoff = int(now.timestamp()) // INTERVAL * INTERVAL
    rows = sorted((usd(t), float(usd(c))) for t, c in candles
                  if cutoff - 288 * INTERVAL <= usd(t) < cutoff)
    if len(rows) < 72 or rows[-1][0] != cutoff - INTERVAL:
        raise ValueError("Insufficient or stale history")
    if any(t % INTERVAL or c <= 0 or not math.isfinite(c) for t, c in rows):
        raise ValueError("Invalid candle")
    if any(b[0] - a[0] != INTERVAL for a, b in zip(rows, rows[1:])):
        raise ValueError("Duplicate or missing candles")
    returns = [math.log(b[1] / a[1]) for a, b in zip(rows, rows[1:])]
    # Floor annualized volatility at 20%; never treat a quiet/constant sample as certainty.
    sigma = max(statistics.stdev(returns) / math.sqrt(INTERVAL), .20 / math.sqrt(365 * 86400))
    if abs(math.log(spot / rows[-1][1])) > max(.03, 8 * sigma * math.sqrt(INTERVAL)):
        raise ValueError("Spot/history disagreement")
    return PriceHistory(spot, sigma, source, len(rows))


class PublicPrices:
    def __init__(self, transport=None):
        self.http = httpx.Client(timeout=10, trust_env=False, follow_redirects=False, transport=transport)
        self.cache = {}

    def close(self):
        self.http.close()

    def reset(self):
        # Successes and failures are cached only for this decision cycle.
        self.cache.clear()

    def get(self, asset: str, now: datetime) -> PriceHistory | None:
        if asset not in {"BTC", "ETH"}:
            return None
        if asset not in self.cache:
            value = None
            for fetch in (self.coinbase, self.kraken):
                try:
                    value = fetch(asset, now)
                    break
                except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError, IndexError):
                    continue
            self.cache[asset] = value
        return self.cache[asset]

    def json(self, url, **params):
        response = self.http.get(url, params=params)
        response.raise_for_status()
        return response.json()

    def coinbase(self, asset, now):
        base = f"https://api.exchange.coinbase.com/products/{asset}-USD"
        ticker = self.json(base + "/ticker")
        if not -5 <= (now - parse_time(ticker["time"])).total_seconds() <= 120:
            raise ValueError("Stale ticker")
        rows = self.json(base + "/candles", granularity=INTERVAL)
        return estimate(ticker["price"], [(r[0], r[4]) for r in rows], now, "coinbase")

    def kraken(self, asset, now):
        pair = "XBTUSD" if asset == "BTC" else "ETHUSD"
        ticker = self.json("https://api.kraken.com/0/public/Ticker", pair=pair)
        history = self.json("https://api.kraken.com/0/public/OHLC", pair=pair, interval=5)
        if ticker["error"] or history["error"]:
            raise ValueError("Kraken rejected request")
        prices = list(ticker["result"].values())
        series = [v for k, v in history["result"].items() if k != "last"]
        if len(prices) != 1 or len(series) != 1:
            raise ValueError("Ambiguous pair")
        # Kraken's ticker has no timestamp: use current bid/ask midpoint, require a
        # tight spot spread and a fresh committed OHLC bar; never use stale last trade.
        bid, ask = float(usd(prices[0]["b"][0])), float(usd(prices[0]["a"][0]))
        if not 0 < bid <= ask or (ask - bid) / bid > .005:
            raise ValueError("Invalid spot book")
        return estimate((bid + ask) / 2, [(r[0], r[4]) for r in series[0]], now, "kraken")

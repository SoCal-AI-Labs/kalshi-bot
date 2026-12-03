"""Small synchronous Trade API v2 adapter. Public interface is read-only."""

import time
from urllib.parse import quote

import httpx

from .auth import Signer
from .config import Settings, local_path
from .models import Snapshot, usd, utcnow
from .risk import RiskRejected

PREFIX = "/trade-api/v2"


class APIError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def segment(value: str) -> str:
    return quote(value, safe="")


class Client:
    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self._signer = None
        self._http = httpx.Client(base_url=settings.base_url, timeout=15,
                                  follow_redirects=False, trust_env=False, transport=transport)

    def close(self):
        self._http.close()

    @property
    def has_credentials(self):
        return bool(self.settings.kalshi_api_key_id.get_secret_value() and
                    self.settings.kalshi_private_key_path)

    def _request(self, method, path, *, auth=False, params=None, body=None):
        if not path.startswith("/") or ".." in path or ":" in path:
            raise ValueError("Invalid API path")
        full_path = PREFIX + path
        if auth and self._signer is None:
            if not self.has_credentials:
                raise APIError("This command requires API credentials")
            self._signer = Signer(self.settings.kalshi_api_key_id.get_secret_value(),
                                  local_path(self.settings.kalshi_private_key_path))
        for attempt in range(3 if method == "GET" else 1):
            headers = self._signer.headers(method, full_path) if auth else {}
            try:
                response = self._http.request(method, full_path, params=params, json=body, headers=headers)
            except httpx.HTTPError:
                if method == "GET" and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise APIError("Network request failed; write outcomes may be unknown") from None
            if method == "GET" and response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            if not 200 <= response.status_code < 300:
                # Never expose response bodies, headers, credentials or URLs.
                raise APIError(f"Kalshi returned HTTP {response.status_code}", response.status_code)
            try:
                value = response.json()
                if not isinstance(value, dict):
                    raise ValueError()
                return value
            except ValueError:
                raise APIError("Invalid API response") from None
        raise APIError("Read retry budget exhausted")

    def get(self, path, *, auth=False, params=None):
        return self._request("GET", path, auth=auth, params=params)

    def pages(self, path, key, *, auth=False, params=None, max_pages=100, complete=True):
        query = {"limit": 100, **(params or {})}
        result, seen = [], set()
        for _ in range(max_pages):
            page = self.get(path, auth=auth, params=query)
            rows = page[key]
            if not isinstance(rows, list):
                raise APIError("Invalid paginated response")
            result.extend(rows)
            cursor = page.get("cursor")
            if not cursor:
                return result
            if cursor in seen:
                raise APIError("Repeated pagination cursor")
            seen.add(cursor)
            query["cursor"] = cursor
        if complete:
            raise APIError("Incomplete account pagination; trading blocked")
        return result

    def markets(self):
        now = utcnow().timestamp()
        params = {"status": "open", "min_close_ts": int(now),
                  "max_close_ts": int(now + self.settings.max_hours_to_expiry * 3600)}
        rows = self.pages("/markets", "markets", max_pages=self.settings.scan_pages, complete=False, params=params)
        # General discovery can be dominated by sports. Add bounded targeted reads.
        if set(self.settings.strategy_names) & {"crypto", "favorite"}:
            from .providers import SERIES
            for series in SERIES:
                rows += self.pages("/markets", "markets", max_pages=self.settings.scan_pages, complete=False,
                                   params={**params, "series_ticker": series})
        return list({row["ticker"]: row for row in rows}.values())

    def subaccounts(self):
        rows = self.get("/portfolio/subaccounts/balances", auth=True)["subaccount_balances"]
        if not isinstance(rows, list):
            raise APIError("Invalid subaccount list; cannot establish account exposure")
        numbers = set()
        for row in rows:
            number = row["subaccount_number"]
            if type(number) is not int or not 0 <= number <= 63:
                raise APIError("Invalid subaccount number")
            numbers.add(number)
        if 0 not in numbers:
            raise APIError("Primary account visibility required to establish account exposure")
        return sorted(numbers)

    def positions(self, *, subaccounts=None):
        # Include manual holdings, all exchange shards and every account page.
        # Omitting subaccount would still default to primary, not all accounts.
        result = []
        for number in self.subaccounts() if subaccounts is None else subaccounts:
            result.extend(self.pages("/portfolio/positions", "market_positions", auth=True,
                                     params={"subaccount": number, "settlement_status": "unsettled"}))
        return result

    def orders(self, status=None, *, subaccount=0):
        params = {"subaccount": subaccount}
        if status:
            params["status"] = status
        return self.pages("/portfolio/orders", "orders", auth=True, params=params)

    def snapshot(self):
        started = utcnow()
        subaccounts = self.subaccounts()
        positions = self.positions(subaccounts=subaccounts)
        orders = [order for number in subaccounts for order in self.orders("resting", subaccount=number)]
        balance = self.get("/portfolio/balance", auth=True, params={"subaccount": 0})
        cash = usd(balance["balance_dollars"]) if "balance_dollars" in balance else usd(balance["balance"]) / 100
        value = usd(balance["portfolio_value"]) / 100
        exposure, tickers = usd(0), set()
        for position in positions:
            qty = usd(position["position_fp"])
            basis = usd(position["market_exposure_dollars"])
            if basis < 0:
                raise APIError("Negative position cost basis")
            if qty != 0 or basis > 0:
                exposure += basis
                tickers.add(position["ticker"])
        for order in orders:
            side = order["outcome_side"]
            if side not in {"yes", "no"}:
                raise APIError("Unknown order direction")
            qty = usd(order["remaining_count_fp"])
            price = usd(order[side + "_price_dollars"])
            if qty < 0 or not 0 < price < 1:
                raise APIError("Invalid resting order")
            # External orders might have an unsupported fee structure. Refuse
            # additional orders rather than guess their eventual fees/exposure.
            if qty:
                raise APIError("Resting account orders must be cancelled before new trades")
        return Snapshot(cash=cash, equity=cash + value, exposure=exposure,
                        tickers=frozenset(tickers), observed_at=started)

    def verify_market(self, intent):
        """Check actual liquidity, price and supported fee schedule before a write."""
        # This endpoint is available only to direct members. The fee bound
        # depends on direct-member balance rounding; FCM accounts fail closed.
        self.get("/portfolio/fills", auth=True, params={"subaccount": 0, "limit": 1})
        market = self.get("/markets/" + segment(intent.ticker))["market"]
        from .models import parse_time
        if market["status"] not in {"open", "active"} or market.get("market_type") != "binary":
            raise APIError("Only open binary markets are supported")
        if parse_time(market["close_time"]) <= utcnow():
            raise APIError("Market has closed")
        event = self.get("/events/" + segment(market["event_ticker"]))["event"]
        series = self.get("/series/" + segment(event["series_ticker"]))["series"]
        fee_type = event.get("fee_type_override") or series["fee_type"]
        multiplier = event.get("fee_multiplier_override")
        multiplier = usd(series["fee_multiplier"] if multiplier is None else multiplier)
        if fee_type not in {"quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees"} or not 0 <= multiplier <= 1:
            raise APIError("Unsupported fee schedule; cannot bound order cost")
        # Reject a fee change close to the write, even if it would lower fees.
        for path, key, field, ticker in [
            ("/series/fee_changes", "series_fee_change_arr", "series_ticker", event["series_ticker"]),
            ("/events/fee_changes", "event_fee_changes", "event_ticker", market["event_ticker"]),
        ]:
            changes = self.pages(path, key, params={field: ticker})
            for change in changes:
                if change[field] == ticker and abs((parse_time(change["scheduled_ts"]) - utcnow()).total_seconds()) < 60:
                    raise APIError("Fee change near submission time")
        book = self.get("/markets/" + segment(intent.ticker) + "/orderbook", auth=True)["orderbook_fp"]
        opposite = "no_dollars" if intent.side == "yes" else "yes_dollars"
        available = usd(0)
        for price, quantity in book[opposite]:
            bid, qty = usd(price), usd(quantity)
            if not 0 < bid < 1 or qty < 0:
                raise APIError("Invalid orderbook")
            if 1 - bid <= intent.price:
                available += qty
        if available < intent.qty:
            # A valid but thin/moved book rejects this candidate, not the cycle.
            raise RiskRejected("Insufficient executable liquidity at the limit price: "
                               f"available={available}, required={intent.qty}, "
                               f"side={intent.side}, limit={intent.price}")

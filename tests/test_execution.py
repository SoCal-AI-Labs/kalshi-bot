import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from kalshi_bot.client import APIError, Client
from kalshi_bot.config import Settings
from kalshi_bot.execution import Broker
from kalshi_bot.models import usd, utcnow
from kalshi_bot.risk import RiskManager, RiskRejected


class Exchange:
    """Deterministic v2 mock; every unrecognized route fails the test."""
    def __init__(self):
        self.requests = []
        self.orders = []
        self.fills = []
        self.settlements = []
        self.cash = "50.00"
        self.timeout_after_accept = False
        self.write_response = None
        self.fee_multiplier = 1
        self.historical_orders = []
        self.historical_fills = []
        self.historical_positions = []
        self.positions = []
        self.books = {}

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path.removeprefix("/trade-api/v2")
        if request.method == "POST":
            assert path == "/portfolio/events/orders"
            body = json.loads(request.content)
            side = "yes" if body["side"] == "bid" else "no"
            price = usd(body["price"])
            order = {"order_id": "order-1", "client_order_id": body["client_order_id"],
                     "ticker": body["ticker"], "outcome_side": side, "status": "executed",
                     "created_time": utcnow().isoformat(), "fill_count_fp": body["count"],
                     "remaining_count_fp": "0.00", "initial_count_fp": body["count"],
                     "yes_price_dollars": str(price), "no_price_dollars": str(1 - price)}
            self.orders = [order]
            self.fills = [{**order, "fill_id": "fill-1", "count_fp": body["count"], "fee_cost": ".10"}]
            if self.timeout_after_accept:
                raise httpx.ReadTimeout("sensitive-server-text", request=request)
            return httpx.Response(201, json=self.write_response or {
                "order_id": "order-1", "fill_count": body["count"], "remaining_count": "0.00",
                "average_fill_price": str(price), "average_fee_paid": ".01", "ts_ms": 1})
        if request.method == "DELETE":
            assert path == "/portfolio/events/orders/order-1"
            assert request.url.params["market_ticker"] == "TEST-MARKET"
            return httpx.Response(200, json={"order_id": "order-1", "reduced_by": "2.00"})
        if path == "/portfolio/balance":
            value = {"balance_dollars": self.cash, "portfolio_value": 0}
        elif path == "/portfolio/subaccounts/balances":
            value = {"subaccount_balances": [{"subaccount_number": 0, "balance": self.cash}]}
        elif path == "/portfolio/positions":
            value = {"market_positions": self.positions, "cursor": ""}
        elif path == "/portfolio/orders":
            rows = self.orders
            if request.url.params.get("status"):
                rows = [o for o in rows if o["status"] == request.url.params["status"]]
            value = {"orders": rows, "cursor": ""}
        elif path == "/portfolio/fills":
            value = {"fills": self.fills}
        elif path == "/historical/orders":
            value = {"orders": self.historical_orders}
        elif path == "/historical/fills":
            value = {"fills": self.historical_fills}
        elif path == "/historical/positions":
            value = {"market_positions": self.historical_positions}
        elif path == "/portfolio/settlements":
            value = {"settlements": self.settlements}
        elif path.startswith("/markets/") and path.endswith("/orderbook"):
            ticker = path.split("/")[2]
            value = {"orderbook_fp": self.books.get(ticker, {
                "no_dollars": [[".60", "100"]], "yes_dollars": [[".60", "100"]]})}
        elif path.startswith("/markets/"):
            value = {"market": {"status": "active", "market_type": "binary", "event_ticker": "EVENT",
                                "close_time": (utcnow() + timedelta(hours=1)).isoformat()}}
        elif path == "/events/EVENT":
            value = {"event": {"series_ticker": "SERIES"}}
        elif path == "/series/SERIES":
            value = {"series": {"fee_type": "quadratic", "fee_multiplier": self.fee_multiplier}}
        elif path == "/series/fee_changes":
            value = {"series_fee_change_arr": []}
        elif path == "/events/fee_changes":
            value = {"event_fee_changes": [], "cursor": ""}
        else:
            raise AssertionError(f"Unexpected API read: {path}")
        return httpx.Response(200, json=value)


def make_broker(exchange, journal, tmp_path, *, live=True, env="prod", enabled="1"):
    settings = Settings(kalshi_env=env, trading_enabled=enabled, kalshi_api_key_id="dummy",
                        kalshi_private_key_path="unused.pem")
    client = Client(settings, transport=httpx.MockTransport(exchange))
    # Signing itself is independently verified against an RSA public key.
    client._signer = SimpleNamespace(headers=lambda *args: {})
    return Broker(client, journal, RiskManager(settings, journal, tmp_path / "STOP"), live=live)


@pytest.mark.parametrize("live,env,enabled", [(False, "prod", "1"), (True, "demo", "0"),
                                            (True, "prod", "0"), (False, "demo", "0")])
def test_no_write_without_all_gates(journal, tmp_path, intent, live, env, enabled):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path, live=live, env=env, enabled=enabled)
    assert broker.submit(intent)["mode"] == "dry_run"
    assert all(r.method == "GET" for r in exchange.requests)
    assert journal.reservations()[0] == 5


@pytest.mark.parametrize("side,book_side,yes_price", [("yes", "bid", "0.4700"), ("no", "ask", "0.5300")])
def test_v2_payload_and_full_lifecycle(journal, tmp_path, intent, side, book_side, yes_price):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path)
    broker.submit(intent.model_copy(update={"side": side}))
    body = json.loads(next(r.content for r in exchange.requests if r.method == "POST"))
    assert body["side"] == book_side and body["price"] == yes_price
    assert body["count"] == "10.00" and body["time_in_force"] == "immediate_or_cancel"
    broker.reconcile()
    broker.reconcile()
    assert journal.db.execute("SELECT count(*) FROM events WHERE event='filled'").fetchone()[0] == 1
    exchange.settlements = [{"ticker": intent.ticker, "settled_time": utcnow().isoformat(),
                             "yes_total_cost_dollars": "4.70", "no_total_cost_dollars": "0",
                             "yes_count_fp": "10", "no_count_fp": "0", "revenue": 1000, "fee_cost": ".10"}]
    broker.reconcile()
    broker.reconcile()
    assert journal.reservations()[0] == 0
    assert journal.summary()["settled_net_pnl_usd"] == "5.20"


def test_cap_check_cannot_be_skipped_by_submit(journal, tmp_path, intent):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path)
    with pytest.raises(RiskRejected, match="Per-order"):
        broker.submit(intent.model_copy(update={"qty": 11}))
    assert not any(r.method == "POST" for r in exchange.requests)


def test_live_cash_not_configured_bankroll_controls_admission(journal, tmp_path, intent):
    exchange = Exchange()
    exchange.cash = "4.99"
    broker = make_broker(exchange, journal, tmp_path)
    with pytest.raises(RiskRejected, match="balance"):
        broker.submit(intent)
    assert all(r.method == "GET" for r in exchange.requests)


def test_timeout_not_retried_and_reconciles_after_restart(journal, tmp_path, intent):
    exchange = Exchange()
    exchange.timeout_after_accept = True
    broker = make_broker(exchange, journal, tmp_path)
    with pytest.raises(APIError, match="outcome unknown"):
        broker.submit(intent)
    assert len([r for r in exchange.requests if r.method == "POST"]) == 1
    assert journal.intents()[0]["status"] == "pending"
    restarted = make_broker(exchange, journal, tmp_path)
    restarted.reconcile()
    assert journal.intents()[0]["status"] == "accepted"
    assert journal.reservations()[0] == 5


def test_archived_orders_fills_and_settlement_recover(journal, tmp_path, intent):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path)
    broker.submit(intent)
    exchange.historical_orders, exchange.orders = exchange.orders, []
    exchange.historical_fills, exchange.fills = exchange.fills, []
    exchange.historical_positions = [{"ticker": intent.ticker, "last_updated_ts": utcnow().isoformat(),
                                      "total_traded_dollars": "4.70", "realized_pnl_dollars": "5.30",
                                      "fees_paid_dollars": ".10"}]
    broker.reconcile()
    broker.reconcile()
    assert journal.reservations()[0] == 0
    assert journal.summary()["settled_net_pnl_usd"] == "5.20"
    assert journal.db.execute("SELECT count(*) FROM events WHERE event='filled'").fetchone()[0] == 1


def test_partial_ioc_logs_cancelled_remainder(journal, tmp_path, intent):
    exchange = Exchange()
    exchange.write_response = {"order_id": "order-1", "fill_count": "3.00", "remaining_count": "0.00",
                               "average_fill_price": ".46", "average_fee_paid": ".01"}
    broker = make_broker(exchange, journal, tmp_path)
    assert broker.submit(intent)["filled_qty"] == "3.00"
    row = journal.db.execute("SELECT * FROM events WHERE event='cancelled'").fetchone()
    assert usd(row["qty"]) == 7
    assert journal.reservations()[0] == 5


def test_malformed_write_response_keeps_pending_reservation(journal, tmp_path, intent):
    exchange = Exchange()
    exchange.write_response = {"order_id": "order-1", "fill_count": "bad"}
    broker = make_broker(exchange, journal, tmp_path)
    with pytest.raises(APIError, match="Unrecognized"):
        broker.submit(intent)
    assert journal.intents()[0]["status"] == "pending"
    assert journal.reservations()[0] == 5


def test_unknown_order_remains_reserved(journal, tmp_path, intent):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path)
    journal.reserve("unknown", intent, usd(5), "pending")
    broker.reconcile()
    with pytest.raises(RiskRejected, match="Unresolved"):
        broker.submit(intent)
    assert all(r.method == "GET" for r in exchange.requests)


def test_unsupported_fees_block_live_write(journal, tmp_path, intent):
    exchange = Exchange()
    exchange.fee_multiplier = 2
    broker = make_broker(exchange, journal, tmp_path)
    with pytest.raises(APIError, match="Unsupported fee"):
        broker.submit(intent)
    assert all(r.method == "GET" for r in exchange.requests)


def test_cancel_allowed_with_stop_but_still_requires_live_gate(journal, tmp_path):
    exchange = Exchange()
    exchange.orders = [{"order_id": "order-1", "ticker": "TEST-MARKET", "status": "resting",
                        "outcome_side": "yes", "yes_price_dollars": ".40", "remaining_count_fp": "2"}]
    (tmp_path / "STOP").touch()
    dry = make_broker(exchange, journal, tmp_path, live=False)
    assert dry.cancel_all()[0]["action"] == "would_cancel"
    assert all(r.method == "GET" for r in exchange.requests)
    live = make_broker(exchange, journal, tmp_path)
    assert live.cancel_all()[0]["action"] == "cancelled"


def test_cancellation_timeout_is_audited_and_not_retried(journal, tmp_path):
    exchange = Exchange()
    exchange.orders = [{"order_id": "order-1", "ticker": "TEST-MARKET", "status": "resting",
                        "outcome_side": "yes", "yes_price_dollars": ".40", "remaining_count_fp": "2"}]
    deletes = []
    def handler(request):
        if request.method == "DELETE":
            deletes.append(request)
            raise httpx.ReadTimeout("unknown", request=request)
        return exchange(request)
    broker = make_broker(handler, journal, tmp_path)
    with pytest.raises(APIError, match="Cancellation outcome unknown"):
        broker.cancel_all()
    assert len(deletes) == 1
    assert [r[0] for r in journal.db.execute("SELECT event FROM events ORDER BY rowid")] == ["cancel_requested", "unknown"]


def test_account_pagination_and_cursor_guard():
    def handler(request):
        return httpx.Response(200, json={"orders": [], "cursor": "repeated"})
    client = Client(Settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(APIError, match="Repeated"):
        client.pages("/portfolio/orders", "orders")


def test_http_error_sanitized():
    client = Client(Settings(), transport=httpx.MockTransport(
        lambda request: httpx.Response(401, json={"error": "secret-marker"})))
    with pytest.raises(APIError) as error:
        client.get("/markets")
    assert str(error.value) == "Kalshi returned HTTP 401"


def test_redirects_are_not_followed():
    client = Client(Settings(), transport=httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"Location": "https://untrusted.invalid"})))
    with pytest.raises(APIError, match="302"):
        client.get("/markets")


def test_demo_write_only_to_demo_host(journal, tmp_path, intent):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path, env="demo")
    assert broker.submit(intent)["mode"] == "live"
    writes = [r for r in exchange.requests if r.method == "POST"]
    assert len(writes) == 1
    assert writes[0].url.host == "external-api.demo.kalshi.co"
    assert journal.reservations()[0] == 5


def test_demo_still_enforces_order_cap(journal, tmp_path, intent):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path, env="demo")
    with pytest.raises(RiskRejected, match="Per-order"):
        broker.submit(intent.model_copy(update={"qty": 11}))
    assert all(r.method == "GET" for r in exchange.requests)

@pytest.mark.parametrize('side,opposite', [('yes', 'no_dollars'), ('no', 'yes_dollars')])
def test_thin_book_is_audited_rejection_before_reservation(journal, tmp_path, intent, side, opposite):
    exchange = Exchange()
    exchange.books[intent.ticker] = {'yes_dollars': [], 'no_dollars': [], opposite: [['.53', '9.99']]}
    broker = make_broker(exchange, journal, tmp_path)
    with pytest.raises(RiskRejected, match='available=9.99, required=10'):
        broker.submit(intent.model_copy(update={'side': side}))
    assert journal.reservations()[0] == 0
    assert all(r.method == 'GET' for r in exchange.requests)
    row = journal.db.execute("SELECT * FROM events WHERE event='rejected'").fetchone()
    assert row['ticker'] == intent.ticker
    assert json.loads(row['reason'])['stage'] == 'verify_market'
    assert 'Insufficient executable liquidity' in journal.csv_path.read_text()


def test_cycle_skips_illiquid_first_proposal_and_places_next(monkeypatch, tmp_path, journal, intent, capsys):
    from kalshi_bot import cli
    exchange = Exchange()
    exchange.books['THIN'] = {'yes_dollars': [['.23', '5']], 'no_dollars': []}
    broker = make_broker(exchange, journal, tmp_path)
    monkeypatch.setattr(cli.Settings, 'load', lambda: broker._client.settings)
    monkeypatch.setattr(cli, 'Client', lambda settings: broker._client)
    monkeypatch.setattr(cli, 'local_path', lambda name: tmp_path / name)
    proposals = [intent.model_copy(update={'ticker': 'THIN', 'side': 'no', 'price': usd('.77'), 'qty': 6}),
                 intent.model_copy(update={'ticker': 'LIQUID', 'side': 'no', 'price': usd('.83'), 'qty': 5}),
                 intent.model_copy(update={'ticker': 'LATER'})]
    monkeypatch.setattr(broker._client, 'markets', lambda: [])
    monkeypatch.setattr(cli.AutomaticStrategies, 'propose', lambda *args: proposals)
    assert cli.main(['run', '--once', '--live']) == 0
    writes = [json.loads(r.content) for r in exchange.requests if r.method == 'POST']
    assert len(writes) == 1
    assert writes[0]['ticker'] == 'LIQUID'
    assert writes[0]['side'] == 'ask' and writes[0]['price'] == '0.1700'
    assert writes[0]['count'] == '5.00'
    rows = journal.db.execute("SELECT event,ticker,reason FROM events WHERE scope='prod-live'").fetchall()
    assert any(r['event'] == 'rejected' and r['ticker'] == 'THIN' for r in rows)
    assert any(r['event'] == 'placed' and r['ticker'] == 'LIQUID' for r in rows)
    assert any(r['event'] == 'skipped' and r['ticker'] == 'LATER' for r in rows)
    assert 'available=5, required=6' in capsys.readouterr().out


@pytest.mark.parametrize('failure', ['timeout', 'http', 'malformed', 'schema'])
def test_failed_attempts_are_audited_and_stop_cycle(monkeypatch, tmp_path, journal, intent, failure, capsys):
    from kalshi_bot import cli
    exchange = Exchange()
    if failure == 'timeout':
        exchange.timeout_after_accept = True
    if failure == 'malformed':
        exchange.write_response = {'invalid': 'secret-marker'}

    def handler(request):
        if failure == 'http' and request.method == 'POST':
            exchange.requests.append(request)
            return httpx.Response(400, json={'message': 'secret-marker'})
        if failure == 'schema' and request.url.path.endswith('/orderbook'):
            return httpx.Response(200, json={'invalid': 'secret-marker'})
        return exchange(request)

    broker = make_broker(handler, journal, tmp_path)
    monkeypatch.setattr(cli.Settings, 'load', lambda: broker._client.settings)
    monkeypatch.setattr(cli, 'Client', lambda settings: broker._client)
    monkeypatch.setattr(cli, 'local_path', lambda name: tmp_path / name)
    monkeypatch.setattr(broker._client, 'markets', lambda: [])
    monkeypatch.setattr(cli.AutomaticStrategies, 'propose', lambda *args: [
        intent, intent.model_copy(update={'ticker': 'LATER'})])
    assert cli.main(['run', '--once', '--live']) == 2
    writes = [r for r in exchange.requests if r.method == 'POST']
    assert len(writes) == (0 if failure == 'schema' else 1)
    rows = journal.db.execute("SELECT event,reason FROM events WHERE scope='prod-live'").fetchall()
    assert any(r['event'] == 'failed' for r in rows)
    assert any(r['event'] == 'skipped' for r in rows)
    assert journal.reservations('prod-live')[0] == (0 if failure == 'schema' else 5)
    text = capsys.readouterr().out + journal.csv_path.read_text()
    assert 'secret-marker' not in text
    if failure == 'http':
        assert 'HTTP 400' in text
    if failure == 'schema':
        assert 'KeyError' in text and 'verify_market' in text


@pytest.mark.parametrize('reason,change', [
    ('Per-order', {'qty': 11}), ('balance', {}), ('Total exposure', {})])
def test_risk_rejections_reach_csv(journal, tmp_path, intent, reason, change):
    exchange = Exchange()
    broker = make_broker(exchange, journal, tmp_path)
    broker._risk.observe(broker.snapshot())
    if reason == 'balance':
        exchange.cash = '4.99'
        # Keep equity stable so this specifically exercises the balance gate.
        broker._journal.set('governor', None)
    if reason == 'Total exposure':
        exchange.positions = [{'ticker': 'MANUAL', 'position_fp': '-60', 'market_exposure_dollars': '46'}]
    with pytest.raises(RiskRejected, match=reason):
        broker.submit(intent.model_copy(update=change))
    assert reason in journal.csv_path.read_text()
    assert not any(r.method == 'POST' for r in exchange.requests)


def test_all_manual_positions_paginated_across_subaccounts_block_exposure(journal, tmp_path, intent):
    exchange = Exchange()
    seen = []

    def handler(request):
        path = request.url.path
        if path.endswith('/subaccounts/balances'):
            return httpx.Response(200, json={'subaccount_balances': [
                {'subaccount_number': 0}, {'subaccount_number': 1}, {'subaccount_number': 1}]})
        if path.endswith('/positions'):
            account = request.url.params['subaccount']
            cursor = request.url.params.get('cursor', '')
            seen.append((account, cursor))
            assert request.url.params['settlement_status'] == 'unsettled'
            assert 'ticker' not in request.url.params and 'count_filter' not in request.url.params
            if account == '0' and not cursor:
                rows, next_cursor = [('MANUAL-YES', '40', '20')], 'next'
            elif account == '0':
                rows, next_cursor = [('MANUAL-NO', '-30', '15')], ''
            else:
                rows, next_cursor = [('MANUAL-OTHER-ACCOUNT', '-20', '11')], ''
            return httpx.Response(200, json={'market_positions': [
                {'ticker': ticker, 'position_fp': qty, 'market_exposure_dollars': cost}
                for ticker, qty, cost in rows], 'cursor': next_cursor})
        return exchange(request)

    broker = make_broker(handler, journal, tmp_path)
    snapshot = broker._client.snapshot()
    assert snapshot.exposure == 46
    assert snapshot.tickers == {'MANUAL-YES', 'MANUAL-NO', 'MANUAL-OTHER-ACCOUNT'}
    assert seen == [('0', ''), ('0', 'next'), ('1', '')]
    broker._risk.observe(snapshot)  # Account already has an established governor.
    with pytest.raises(RiskRejected, match='Total exposure'):
        broker.submit(intent)
    assert not any(r.method == 'POST' for r in exchange.requests)


@pytest.mark.parametrize('problem', ['repeated_cursor', 'missing_cost', 'negative_cost', 'missing_primary'])
def test_incomplete_account_exposure_fails_closed(journal, tmp_path, intent, problem):
    exchange = Exchange()

    def handler(request):
        if problem == 'missing_primary' and request.url.path.endswith('/subaccounts/balances'):
            return httpx.Response(200, json={'subaccount_balances': [{'subaccount_number': 1}]})
        if request.url.path.endswith('/positions'):
            row = {'ticker': 'MANUAL', 'position_fp': '-4', 'market_exposure_dollars': '2'}
            if problem == 'missing_cost':
                del row['market_exposure_dollars']
            if problem == 'negative_cost':
                row['market_exposure_dollars'] = '-1'
            return httpx.Response(200, json={'market_positions': [row],
                                             'cursor': 'again' if problem == 'repeated_cursor' else ''})
        return exchange(request)

    broker = make_broker(handler, journal, tmp_path)
    with pytest.raises((APIError, KeyError)):
        broker.submit(intent)
    assert not any(r.method == 'POST' for r in exchange.requests)
    assert journal.db.execute("SELECT count(*) FROM events WHERE event='failed'").fetchone()[0] == 1

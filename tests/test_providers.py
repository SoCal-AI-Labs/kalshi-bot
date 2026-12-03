import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from kalshi_bot.config import Settings
from kalshi_bot.models import usd, utcnow
from kalshi_bot.providers import AutomaticStrategies, CryptoStrategy, FavoriteStrategy, contract, probability
from kalshi_bot.public_prices import PublicPrices


def market(now, **changes):
    rule = "If the simple average of the sixty seconds of CF Benchmarks' Bitcoin Real-Time Index (BRTI) before 7 PM EST is above 60000 at 7 PM EST on Nov 26, 2026, then the market resolves to Yes."
    return {"ticker": "KXBTCD-TEST-T60000", "event_ticker": "KXBTCD-TEST", "title": "Bitcoin price?",
            "status": "active", "market_type": "binary", "close_time": (now + timedelta(hours=1)).isoformat(),
            "volume_24h_fp": "2000", "strike_type": "greater", "floor_strike": 60000,
            "rules_primary": rule, "yes_bid_dollars": ".85", "yes_ask_dollars": ".86",
            "no_bid_dollars": ".14", "no_ask_dollars": ".15", **changes}


def feed(now, *, coinbase_down=False, all_down=False, stale=False, bad_candles=False, gap=False):
    requests = []
    end = int(now.timestamp()) // 300 * 300
    rows = [[end - i * 300, 69000, 71000, 70000, 70000 + (i % 2) * 10, 100] for i in range(1, 289)]
    if bad_candles:
        rows[0][4] = 'NaN'
    if gap:
        rows.pop(50)
    def handler(request):
        requests.append(request)
        assert request.method == 'GET'
        assert not any('key' in name.lower() or 'authorization' in name.lower() for name in request.headers)
        if all_down or (coinbase_down and request.url.host == 'api.exchange.coinbase.com'):
            return httpx.Response(503)
        if request.url.path.endswith('/ticker'):
            return httpx.Response(200, json={'price': '70000', 'time': (now - timedelta(minutes=10) if stale else now).isoformat()})
        if request.url.path.endswith('/candles'):
            return httpx.Response(200, json=rows)
        if request.url.path.endswith('/Ticker'):
            return httpx.Response(200, json={'error': [], 'result': {'XXBTZUSD': {'a': ['70001'], 'b': ['69999']}}})
        if request.url.path.endswith('/OHLC'):
            # Include the current uncommitted candle, which must be ignored.
            kraken = rows + [[end, 1, 1, 1, 1, 100]]
            return httpx.Response(200, json={'error': [], 'result': {'XXBTZUSD': kraken, 'last': end}})
        raise AssertionError(request.url)
    return PublicPrices(httpx.MockTransport(handler)), requests


def test_crypto_probability_edge_size_and_cache():
    now = utcnow()
    prices, requests = feed(now)
    try:
        strategy = CryptoStrategy(Settings(), prices)
        proposals = strategy.propose([market(now), market(now, ticker='KXBTCD-TEST-T61000')], now)
        assert len(proposals) == 2 and len(requests) == 2
        p = proposals[0]
        assert p.provider == 'crypto' and p.side == 'yes'
        assert p.model_probability == Decimal('.98')
        assert p.edge == p.model_probability - p.price - Decimal('.03')
        assert p.qty * (p.price + Decimal('.03')) <= 5
        assert 'coinbase' in p.reason
    finally:
        prices.close()


@pytest.mark.parametrize('options', [{'coinbase_down': True}, {'stale': True}])
def test_fallback_to_kraken(options):
    now = utcnow()
    prices, requests = feed(now, **options)
    try:
        assert prices.get('BTC', now).source == 'kraken'
        assert any(r.url.path.endswith('/OHLC') for r in requests)
    finally:
        prices.close()


@pytest.mark.parametrize('options', [{'all_down': True}, {'bad_candles': True}, {'gap': True}])
def test_invalid_or_unavailable_history_abstains(options):
    now = utcnow()
    prices, requests = feed(now, **options)
    try:
        assert CryptoStrategy(Settings(), prices).propose([market(now)], now) == []
        count = len(requests)
        assert prices.get('BTC', now) is None
        assert len(requests) == count
    finally:
        prices.close()


@pytest.mark.parametrize('changes', [
    {'strike_type': 'functional'}, {'floor_strike': 61000}, {'floor_strike': 'NaN'},
    {'cap_strike': 80000}, {'custom_strike': {'barrier': True}}, {'title': 'Ethereum price?'},
    {'ticker': 'KXBTC15M-TEST'}, {'event_ticker': 'KXETH-TEST'}, {'rules_primary': 'Will Bitcoin touch $60000?'},
    {'rules_primary': ''}, {'rules_primary': None}, {'close_time': None}, {'market_type': 'scalar'}, {'status': 'closed'}, {'volume_24h_fp': '999'},
    {'yes_ask_dollars': 'NaN'}, {'yes_bid_dollars': '.10'},
])
def test_crypto_abstains_on_parse_or_liquidity_doubt(changes):
    now = utcnow()
    prices, _ = feed(now)
    try:
        assert CryptoStrategy(Settings(), prices).propose([market(now, **changes)], now) == []
    finally:
        prices.close()


def test_strike_mapping_and_lognormal_direction():
    now = utcnow()
    above = market(now)
    below = market(now, strike_type='less', floor_strike=None, cap_strike=60000,
                   rules_primary=above['rules_primary'].replace('above', 'below'))
    between = market(now, strike_type='between', floor_strike=60000, cap_strike=80000,
                     rules_primary=above['rules_primary'].replace('above 60000', 'between 60000 and 80000'))
    assert contract(above) == ('BTC', (60000, None))
    assert contract(below) == ('BTC', (None, 60000))
    assert contract(between) == ('BTC', (60000, 80000))
    between['rules_primary'] = between['rules_primary'].replace('60000 and 80000', '60000-80000')
    assert contract(between) == ('BTC', (60000, 80000))
    greater = probability(70000, .0001, 3600, contract(above)[1])
    less = probability(70000, .0001, 3600, contract(below)[1])
    assert greater + less == pytest.approx(1)
    assert probability(70000, .0001, 3600, contract(between)[1]) > .99
    assert probability(70000, .0001, 3600, (70000, None)) < .5  # zero arithmetic drift


def test_eth_and_no_side():
    now = utcnow()
    value = market(now)
    value.update(ticker='KXETHD-TEST', event_ticker='KXETHD-TEST', title='Ethereum price?', floor_strike=80000,
                 yes_bid_dollars='.14', yes_ask_dollars='.15', no_bid_dollars='.85', no_ask_dollars='.86',
                 rules_primary=value['rules_primary'].replace('Bitcoin', 'Ethereum').replace('BRTI', 'ERTI').replace('60000', '80000'))
    prices, requests = feed(now)
    try:
        p = CryptoStrategy(Settings(), prices).propose([value], now)[0]
        assert p.side == 'no' and p.edge > 0
        assert '/ETH-USD/' in requests[0].url.path
    finally:
        prices.close()


def test_favorite_small_size_and_default_selection():
    now = utcnow()
    prices, _ = feed(now)
    try:
        proposals = AutomaticStrategies(Settings(), prices).propose([market(now)], now)
        assert len(proposals) == 1
        assert proposals[0].provider == 'favorite' and proposals[0].qty == 1
        assert proposals[0].model_probability == Decimal('.97')
        assert proposals[0].edge == Decimal('.08')
        crypto = AutomaticStrategies(Settings(strategies='crypto'), prices).propose([market(now)], now)
        assert crypto[0].provider == 'crypto' and crypto[0].qty == 5
        favorite = AutomaticStrategies(Settings(strategies='favorite'), prices).propose([market(now)], now)
        assert favorite[0].provider == 'favorite'
    finally:
        prices.close()


@pytest.mark.parametrize('changes', [{'yes_bid_dollars': '.83', 'yes_ask_dollars': '.84'},
                                    {'yes_bid_dollars': '.96', 'yes_ask_dollars': '.97'},
                                    {'yes_bid_dollars': '.82'}, {'volume_24h_fp': '999'},
                                    {'ticker': 'SPORTS-TEST', 'event_ticker': 'SPORTS'}])
def test_favorite_filters_and_no_invented_edge(changes):
    now = utcnow()
    prices, _ = feed(now)
    try:
        strategy = FavoriteStrategy(Settings(), CryptoStrategy(Settings(), prices))
        assert strategy.propose([market(now, **changes)], now) == []
    finally:
        prices.close()


@pytest.mark.parametrize('hours', [-1, .1, 25])
def test_expiry_filters(hours):
    now = utcnow()
    prices, requests = feed(now)
    try:
        value = market(now, close_time=(now + timedelta(hours=hours)).isoformat())
        assert AutomaticStrategies(Settings(), prices).propose([value], now) == []
        assert requests == []
    finally:
        prices.close()


def test_all_proposals_audited_without_reservations(journal):
    now = utcnow()
    prices, _ = feed(now)
    try:
        proposals = AutomaticStrategies(Settings(), prices).propose([market(now)], now)
        journal.proposals(proposals)
        row = journal.db.execute('SELECT * FROM events').fetchone()
        detail = json.loads(row['reason'])
        assert row['event'] == 'proposal'
        assert detail['provider'] == 'favorite'
        assert usd(detail['model_probability']) - usd(detail['ask']) - usd('.03') == usd(detail['edge'])
        assert detail['reason']
        assert journal.reservations()[0] == 0
        assert journal.summary()['settled_net_pnl_usd'] == '0'
    finally:
        prices.close()


def test_discovery_adds_bounded_crypto_queries_and_deduplicates():
    from kalshi_bot.client import Client
    calls = []
    def handler(request):
        calls.append(request)
        assert request.method == 'GET' and request.url.path.endswith('/markets')
        return httpx.Response(200, json={'markets': [{'ticker': 'SAME'}], 'cursor': 'more'})
    client = Client(Settings(scan_pages=1), transport=httpx.MockTransport(handler))
    try:
        assert client.markets() == [{'ticker': 'SAME'}]
        assert len(calls) == 5
        assert {r.url.params.get('series_ticker') for r in calls} == {None, 'KXBTC', 'KXBTCD', 'KXETH', 'KXETHD'}
    finally:
        client.close()


def test_bad_completed_candle_timestamps_fail_closed():
    from kalshi_bot.public_prices import estimate
    now = utcnow()
    end = int(now.timestamp()) // 300 * 300
    rows = [(end - i * 300, 70000) for i in range(1, 289)]
    for bad in (rows[1:], rows[:71], rows + [rows[0]], [(t + .1, c) for t, c in rows]):
        with pytest.raises(ValueError):
            estimate(70000, bad, now, 'test')
    assert estimate(70000, rows, now, 'test').sigma_per_sqrt_second > 0

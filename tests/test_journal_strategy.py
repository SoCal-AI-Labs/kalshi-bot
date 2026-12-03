import csv
import json
from datetime import timedelta

import pytest

from kalshi_bot.config import Settings
from kalshi_bot.journal import Journal, process_lock
from kalshi_bot.models import utcnow
from kalshi_bot.strategy import ForecastStrategy


def test_append_only_deduplicated_csv(journal):
    journal.record("one", "placed", ticker="A", reason="forecast, with comma")
    prefix = journal.csv_path.read_bytes()
    journal.record("two", "filled", ticker="A", qty=2, cost="1.10")
    assert journal.csv_path.read_bytes().startswith(prefix)
    journal.record("two", "filled", ticker="A", qty=2, cost="1.10")
    with journal.csv_path.open(newline="", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 2


def test_sqlite_commit_before_csv_recovered(journal):
    journal.record("one", "placed")
    journal.csv_path.unlink()
    journal.sync_csv()
    assert "placed" in journal.csv_path.read_text()


def test_partial_csv_fails_closed(journal):
    with journal.csv_path.open("a") as f:
        f.write("broken,partial\n")
    with pytest.raises(RuntimeError, match="mismatch"):
        journal.sync_csv()


def test_process_lock_blocks_second_writer(tmp_path):
    with process_lock(tmp_path):
        with pytest.raises(RuntimeError, match="Another bot"):
            with process_lock(tmp_path):
                pass


def test_dry_and_live_journals_are_separate(tmp_path):
    a, b = Journal(tmp_path, "demo-dry"), Journal(tmp_path, "prod-live")
    try:
        a.set("governor", {"halted": True})
        assert b.get("governor") is None
        b.record("settled", "closed", pnl="1.25")
        assert a.summary("prod-live")["settled_net_pnl_usd"] == "1.25"
        assert a.scope == "demo-dry"
    finally:
        a.close()
        b.close()


def market(now):
    return {"ticker": "TEST", "status": "active", "market_type": "binary",
            "close_time": (now + timedelta(hours=2)).isoformat(), "volume_24h_fp": "2000.00",
            "yes_bid_dollars": ".43", "yes_ask_dollars": ".45", "no_bid_dollars": ".55", "no_ask_dollars": ".57"}


def test_forecast_strategy_transparent_edge_and_size(tmp_path):
    now = utcnow()
    path = tmp_path / "forecasts.json"
    path.write_text(json.dumps({"TEST": {"probability_yes": ".60", "as_of": now.isoformat()}}))
    strategy = ForecastStrategy(Settings(forecasts_path=str(path)))
    proposals = strategy.propose([market(now)], now)
    assert len(proposals) == 1
    assert proposals[0].side == "yes" and proposals[0].qty == 10
    assert "net edge=0.12" in proposals[0].reason


@pytest.mark.parametrize("change", [{"volume_24h_fp": "1"}, {"yes_bid_dollars": ".1"},
                                   {"yes_ask_dollars": "NaN"}, {"status": "closed"}])
def test_strategy_abstains_on_bad_markets(tmp_path, change):
    now = utcnow()
    path = tmp_path / "forecasts.json"
    path.write_text(json.dumps({"TEST": {"probability_yes": ".6", "as_of": now.isoformat()}}))
    assert ForecastStrategy(Settings(forecasts_path=str(path))).propose([{**market(now), **change}], now) == []


def test_no_forecasts_no_trades(tmp_path):
    assert ForecastStrategy(Settings(forecasts_path=str(tmp_path / "absent.json"))).propose([market(utcnow())], utcnow()) == []

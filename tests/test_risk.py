from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from kalshi_bot.config import Settings
from kalshi_bot.models import OrderIntent, usd
from kalshi_bot.risk import RiskManager, RiskRejected


def test_exact_order_cap_with_fees(risk, intent, snapshot):
    assert risk.check(intent, snapshot) == usd(5)


@pytest.mark.parametrize("changes,match", [
    ({"qty": 11}, "Per-order"), ({"price": usd(".471")}, "Per-order")])
def test_order_cap(risk, intent, snapshot, changes, match):
    with pytest.raises(RiskRejected, match=match):
        risk.check(intent.model_copy(update=changes), snapshot)


@pytest.mark.parametrize("exposure,cash,match", [
    ("46", "100", "Total exposure"), ("0", "4.99", "balance"),
    ("41", "45", "balance")])
def test_exposure_and_cash_caps(risk, intent, snapshot, exposure, cash, match):
    with pytest.raises(RiskRejected, match=match):
        risk.check(intent, snapshot.model_copy(update={"exposure": usd(exposure), "cash": usd(cash)}))


def test_exact_total_cap(risk, intent, snapshot):
    assert risk.check(intent, snapshot.model_copy(update={"exposure": usd(45), "cash": usd(50)})) == 5


def test_reservations_survive_restart(risk, intent, snapshot, journal):
    journal.reserve("first", intent, usd(5), "dry_run")
    restarted = RiskManager(Settings(), journal, risk.stop_path)
    with pytest.raises(RiskRejected, match="Already exposed"):
        restarted.check(intent, snapshot)
    another = intent.model_copy(update={"ticker": "OTHER"})
    with pytest.raises(RiskRejected, match="Total exposure"):
        restarted.check(another, snapshot.model_copy(update={"exposure": usd(41), "cash": usd(100)}))


def test_unresolved_submission_blocks_every_market(risk, intent, snapshot, journal):
    journal.reserve("unknown", intent, usd(5), "pending")
    with pytest.raises(RiskRejected, match="Unresolved"):
        risk.check(intent.model_copy(update={"ticker": "OTHER"}), snapshot)


def test_daily_loss_includes_unrealized_and_latches(risk, intent, snapshot, journal):
    now = datetime(2026, 1, 5, 10, tzinfo=UTC)
    snapshot = snapshot.model_copy(update={"observed_at": now})
    risk.check(intent, snapshot, now)
    # Cash need not change: marking down open holdings alone lowers equity.
    loss = snapshot.model_copy(update={"equity": usd(40)})
    with pytest.raises(RiskRejected, match="Daily loss"):
        risk.check(intent, loss, now)
    restarted = RiskManager(Settings(), journal, risk.stop_path)
    with pytest.raises(RiskRejected, match="Daily loss"):
        restarted.check(intent, snapshot, now)
    tomorrow = now + timedelta(days=1)
    assert restarted.check(intent, snapshot.model_copy(update={"observed_at": tomorrow}), tomorrow) == 5


def test_overnight_loss_not_erased(risk, intent, snapshot):
    now = datetime(2026, 1, 5, 23, 59, tzinfo=UTC)
    risk.check(intent, snapshot.model_copy(update={"observed_at": now}), now)
    later = now + timedelta(minutes=2)
    with pytest.raises(RiskRejected, match="Daily loss"):
        risk.check(intent, snapshot.model_copy(update={"observed_at": later, "equity": usd(40)}), later)


def test_drawdown_from_persisted_peak(journal, intent, snapshot, tmp_path):
    risk = RiskManager(Settings(max_daily_loss_usd=100), journal, tmp_path / "STOP")
    risk.check(intent, snapshot)
    with pytest.raises(RiskRejected, match="Drawdown"):
        risk.check(intent, snapshot.model_copy(update={"equity": usd(35)}))


def test_stop_file(risk, intent, snapshot):
    risk.stop_path.touch()
    with pytest.raises(RiskRejected, match="STOP"):
        risk.check(intent, snapshot)


def test_max_positions_counts_pending(risk, intent, snapshot, journal):
    for n in range(8):
        journal.reserve(str(n), intent.model_copy(update={"ticker": f"TEST-{n}"}), usd(1), "dry_run")
    with pytest.raises(RiskRejected, match="Maximum open"):
        risk.check(intent, snapshot)


def test_max_positions_counts_account_holdings(risk, intent, snapshot):
    with pytest.raises(RiskRejected, match="Maximum open"):
        risk.check(intent, snapshot.model_copy(update={"tickers": frozenset(f"X-{n}" for n in range(8))}))


def test_stale_snapshot(risk, intent, snapshot):
    with pytest.raises(RiskRejected, match="stale"):
        risk.check(intent, snapshot, snapshot.observed_at + timedelta(seconds=16))


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "0"])
def test_nonfinite_or_nonpositive_config(value):
    with pytest.raises(ValidationError):
        Settings(max_order_usd=value)


@pytest.mark.parametrize("changes", [{"qty": -1}, {"qty": True}, {"price": usd(1)},
                                    {"side": "sell"}, {"price": float("nan")}])
def test_strategy_cannot_bypass_validation(risk, intent, snapshot, changes):
    with pytest.raises(ValidationError):
        risk.check(intent.model_copy(update=changes), snapshot)


def test_corrupt_state_fails_closed(risk, intent, snapshot, journal):
    journal.set("governor", {"day": "2026-01-01"})
    with pytest.raises((KeyError, RiskRejected)):
        risk.check(intent, snapshot)


def test_smaller_configured_exposure_cap(journal, intent, snapshot, tmp_path):
    risk = RiskManager(Settings(max_total_exposure_usd=4), journal, tmp_path / "STOP")
    with pytest.raises(RiskRejected, match="Total exposure"):
        risk.check(intent, snapshot)

@pytest.mark.parametrize('ticker,price,qty,budget', [
    ('KXBTCD-26NOV2710-T60999.99', '.77', 6, '4.80'),
    ('KXBTCD-26NOV2710-T61099.99', '.82', 5, '4.25'),
    ('KXBTCD-26NOV2710-T60899.99', '.70', 6, '4.38'),
    ('KXETHD-26NOV2710-T1709.99', '.83', 5, '4.30'),
    ('KXETHD-26NOV2710-T1704.99', '.75', 6, '4.68'),
])
def test_round3_historical_proposals_fit_unchanged_caps(risk, snapshot, ticker, price, qty, budget):
    proposal = OrderIntent(ticker=ticker, side='no', price=usd(price), qty=qty,
                           reason='2026-11-27 06:36 cycle regression')
    assert risk.check(proposal, snapshot) == usd(budget)

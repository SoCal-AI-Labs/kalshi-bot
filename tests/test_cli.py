import json
from types import SimpleNamespace

import pytest

from kalshi_bot import cli
from kalshi_bot.config import Settings
from kalshi_bot.journal import Journal
from kalshi_bot.models import OrderIntent, usd, utcnow


def setup_cli(monkeypatch, tmp_path):
    settings = Settings(kalshi_env='prod', trading_enabled='0')
    monkeypatch.setattr(cli.Settings, 'load', lambda: settings)
    monkeypatch.setattr(cli, 'local_path', lambda name: tmp_path / name)
    client = SimpleNamespace(settings=settings, has_credentials=False, close=lambda: None,
                             markets=lambda: [])
    monkeypatch.setattr(cli, 'Client', lambda settings: client)
    intents = [OrderIntent(ticker=ticker, side='yes', price=usd('.50'), qty=1,
                           provider='crypto', model_probability=usd('.70'), edge=usd('.17'), reason='model evidence')
               for ticker in ('FIRST', 'SECOND')]
    monkeypatch.setattr(cli.AutomaticStrategies, 'propose', lambda *args: intents)
    return settings


@pytest.mark.parametrize('command,reservations', [('scan', 0), ('run', 1)])
def test_cli_journals_every_proposal_before_one_admission(monkeypatch, tmp_path, capsys, command, reservations):
    setup_cli(monkeypatch, tmp_path)
    assert cli.main([command] + (['--once'] if command == 'run' else [])) == 0
    journal = Journal(tmp_path / 'data', 'prod-dry')
    try:
        rows = journal.db.execute("SELECT reason FROM events WHERE event='proposal'").fetchall()
        assert len(rows) == 2
        assert all(json.loads(r['reason'])['provider'] == 'crypto' for r in rows)
        assert len(journal.intents()) == reservations
        assert journal.db.execute("SELECT COUNT(*) FROM events WHERE event='filled'").fetchone()[0] == 0
    finally:
        journal.close()
    assert 'SECOND' in capsys.readouterr().out


def test_report_plain_english_last_five_and_no_fake_returns(monkeypatch, tmp_path, capsys):
    setup_cli(monkeypatch, tmp_path)
    journal = Journal(tmp_path / 'data', 'prod-dry')
    for i in range(6):
        journal.record(str(i), 'dry_run', ticker=f'TICKER{i}', price='.50', qty=1, reason='test')
    journal.close()
    assert cli.main(['report']) == 0
    text = capsys.readouterr().out
    for value in ('configured budget', 'Cash: $50.00', 'Exposure: $0.00', 'Open positions: 0',
                  "Today's P&L (UTC): $0.00", 'Total P&L since first observation: $0.00', 'not fills'):
        assert value in text
    assert 'TICKER0' not in text
    assert text.count('- 20') == 5


def test_report_uses_established_live_pnl_without_write_opt_in(monkeypatch, tmp_path, capsys):
    from kalshi_bot.models import Snapshot
    from kalshi_bot.risk import RiskManager
    settings = setup_cli(monkeypatch, tmp_path)
    journal = Journal(tmp_path / 'data', 'prod-live')
    before = Snapshot(cash=usd(50), equity=usd(50), exposure=usd(0), observed_at=utcnow())
    RiskManager(settings, journal, tmp_path / 'STOP').observe(before)
    journal.close()
    current = before.model_copy(update={'cash': usd(53), 'equity': usd(53), 'observed_at': utcnow()})
    client = SimpleNamespace(settings=settings, has_credentials=True, close=lambda: None,
                             snapshot=lambda: current)
    monkeypatch.setattr(cli, 'Client', lambda settings: client)
    assert cli.main(['report']) == 0
    text = capsys.readouterr().out
    assert 'prod-live' in text
    assert 'Total P&L since first observation: $3.00' in text
    assert "Today's P&L (UTC): $3.00" in text

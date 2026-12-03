"""CLI: safe defaults, explicit write gate, sanitized operational errors."""

import argparse
import json
import sqlite3
import time
import uuid
from contextlib import ExitStack

from pydantic import ValidationError

from .client import APIError, Client
from .config import Settings, local_path
from .execution import Broker, scope_for
from .journal import Journal, process_lock
from .models import usd, utcnow
from .risk import RiskManager, RiskRejected
from .providers import AutomaticStrategies
from .public_prices import PublicPrices


def output(value):
    print(json.dumps(value, indent=2, default=str))


def skip_proposals(journal, proposals, reason):
    for intent in proposals:
        journal.record("skipped:" + uuid.uuid4().hex, "skipped", ticker=intent.ticker,
                       side=intent.side, price=intent.price, qty=intent.qty, reason=reason)
        output({"ticker": intent.ticker, "skipped": reason})


def chat_report(settings, client, journal, snapshot):
    summary = journal.summary()
    reserved, _ = journal.reservations()
    source = "exchange" if client.has_credentials else "configured budget, not exchange cash"
    print(f"Kalshi {journal.scope} ({source}), as of {snapshot.observed_at.isoformat()}.")
    print(f"Cash: ${snapshot.cash:.2f}. Exposure: ${snapshot.exposure:.2f}; reservations: ${reserved:.2f}.")
    names = ", ".join(sorted(snapshot.tickers)) or "none"
    print(f"Open positions: {len(snapshot.tickers)} ({names}).")
    print(f"Today's P&L (UTC): ${usd(summary['daily_pnl_usd']):.2f}. "
          f"Total P&L since first observation: ${usd(summary['observed_account_pnl_usd']):.2f}.")
    print("Dry-run proposals are not fills; account transfers affect observed P&L.")
    events = journal.db.execute("SELECT * FROM events WHERE scope LIKE ? ORDER BY rowid DESC LIMIT 5",
                                (settings.kalshi_env + "-%",)).fetchall()
    print("Last 5 journal events:" if events else "No journal events yet.")
    for event in events:
        reason = event["reason"]
        if event["event"] == "proposal":
            reason = json.loads(reason)["reason"]
        brief = " ".join(reason.split())
        brief = brief if len(brief) <= 180 else brief[:177] + "..."
        print(f"- {event['timestamp']} [{event['scope']}] {event['event']}: {event['ticker']} "
              f"{event['side']} {event['qty']} @ ${event['price']}. " + brief)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Kalshi bot: demo and dry-run by default")
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("scan", "run", "status", "pnl", "positions", "cancel-all", "report"):
        sub = subs.add_parser(name)
        sub.add_argument("--live", action="store_true", help="With TRADING_ENABLED=1, permit writes to the selected prod/demo environment")
        if name == "run":
            sub.add_argument("--once", action="store_true", help="One scan/decision cycle")
    args = parser.parse_args(argv)
    try:
        settings = Settings.load()
        with ExitStack() as stack:
            client = Client(settings)
            stack.callback(client.close)
            prices = PublicPrices()
            stack.callback(prices.close)
            strategy = AutomaticStrategies(settings, prices)
            mode = "live" if settings.write_allowed(args.live) else "dry_run"
            data = local_path("data")
            stack.enter_context(process_lock(data))
            journal = Journal(data, scope_for(settings, args.live if args.command != "scan" else False))
            stack.callback(journal.close)
            if args.command == "report" and client.has_credentials:
                # Reporting live account P&L must not require enabling order writes.
                # Only reuse an established baseline; never initialize a live scope
                # here and bypass the broker's first-observation flat-account check.
                live_scope = settings.kalshi_env + "-live"
                if journal.get("governor", live_scope) is not None:
                    journal.scope = live_scope
            risk = RiskManager(settings, journal, local_path("STOP"))
            broker = Broker(client, journal, risk, live=args.live)
            if args.command == "scan":
                markets = client.markets()
                intents = strategy.propose(markets, utcnow())
                journal.proposals(intents)
                output({"environment": settings.kalshi_env, "mode": "read_only", "markets_scanned": len(markets),
                        "page_limit_per_query": settings.scan_pages,
                        "proposals": [i.model_dump(mode="json") for i in intents]})
            elif args.command == "pnl":
                # Offline view; run/status reconcile authenticated live observations.
                scopes = {r[0] for r in journal.db.execute(
                    "SELECT scope FROM state UNION SELECT scope FROM events UNION SELECT scope FROM intents")}
                scopes = {scope for scope in scopes if scope.startswith(settings.kalshi_env + "-")}
                output({"environment": settings.kalshi_env,
                        "journals": [journal.summary(scope) for scope in sorted(scopes or {journal.scope})]})
            elif args.command == "positions":
                output({"environment": settings.kalshi_env, "positions": client.positions()})
            elif args.command == "cancel-all":
                output({"mode": mode, "orders": broker.cancel_all()})
            elif args.command in {"status", "report"}:
                broker.reconcile()
                snapshot = broker.snapshot()
                state = risk.observe(snapshot)
                if args.command == "report":
                    chat_report(settings, client, journal, snapshot)
                    return 0
                output({"environment": settings.kalshi_env, "mode": mode,
                        "stop_file": risk.stop_path.exists(), "daily_loss_halted": state["halted"],
                        "drawdown_halted": usd(state["peak_equity"]) - snapshot.equity >= settings.max_drawdown_usd,
                        "account_source": "exchange" if client.has_credentials else "configured_dry_run_budget",
                        "account": snapshot.model_dump(mode="json"), "journal": journal.summary()})
            else:
                output({"environment": settings.kalshi_env, "mode": mode, "interval_seconds": settings.poll_interval})
                while True:
                    broker.reconcile()
                    risk.observe(broker.snapshot())
                    markets = client.markets()
                    proposals = strategy.propose(markets, utcnow())
                    journal.proposals(proposals)
                    output({"markets_scanned": len(markets), "proposals": [i.model_dump(mode="json") for i in proposals]})
                    # At most one order per cycle; no tight-loop balance polling.
                    for index, intent in enumerate(proposals):
                        try:
                            output(broker.submit(intent))
                        except RiskRejected as exc:
                            output({"ticker": intent.ticker, "blocked": str(exc)})
                            continue
                        except Exception:
                            skip_proposals(journal, proposals[index + 1:],
                                           "Cycle aborted after submission/preflight failure; see failed event")
                            raise
                        skip_proposals(journal, proposals[index + 1:], "One order per cycle limit reached")
                        break
                    if args.once:
                        break
                    time.sleep(settings.poll_interval)
        return 0
    except KeyboardInterrupt:
        output({"stopped": "Interrupted; existing positions remain"})
        return 130
    except ValidationError:
        output({"error": "Invalid configuration or data; check types, positive limits, and local paths"})
        return 2
    except (APIError, RiskRejected) as exc:
        output({"error": str(exc)})
        return 2
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as exc:
        # Avoid a traceback or arbitrary server/config content leaking credentials.
        output({"error": "Operation failed safely; inspect configuration, API schema, and local journal integrity",
                "error_type": type(exc).__name__})
        return 2

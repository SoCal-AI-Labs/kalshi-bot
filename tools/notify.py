"""Send new live trade events / halts to a signed webhook. Batches per cycle."""
import csv, hashlib, hmac, json, os, subprocess, sys, time, urllib.request
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("NOTIFY_WEBHOOK_URL", "")
SECRET_FILE = ROOT / "secrets" / "webhook_secret.txt"
STATE = ROOT / "data" / "notified.json"
SKIP = ("proposal", "audit", "reserv", "snapshot", "reject", "skip")
def main():
    if not URL or not SECRET_FILE.exists():
        return
    state = json.loads(STATE.read_text()) if STATE.exists() else {"seen": [], "halted": False, "init": False}
    seen = set(state["seen"])
    rows = list(csv.DictReader(open(ROOT / "data" / "trades.csv", newline="", encoding="utf-8")))
    new = [r for r in rows if r["event_id"] not in seen and "dry" not in r["scope"] and not any(s in r["event"].lower() for s in SKIP)]
    win = ROOT / ".venv" / "Scripts" / "python.exe"
    unix = ROOT / ".venv" / "bin" / "python"
    if win.exists():
        py = str(win)
    elif unix.exists():
        py = str(unix)
    else:
        py = sys.executable
    st = json.loads(subprocess.run([py, "-m", "kalshi_bot", "status"], cwd=ROOT, capture_output=True, text=True).stdout or "{}")
    halted = bool(st.get("daily_loss_halted") or st.get("drawdown_halted") or st.get("stop_file"))
    halt_change = halted != state.get("halted", False)
    state["seen"] = [r["event_id"] for r in rows]
    state["halted"] = halted
    first = not state.get("init")
    state["init"] = True
    STATE.write_text(json.dumps(state))
    if first or not (new or halt_change):
        return
    report = subprocess.run([py, "-m", "kalshi_bot", "report"], cwd=ROOT, capture_output=True, text=True).stdout
    body = json.dumps({"events": [{k: r[k] for k in ("timestamp","event","ticker","side","price","qty","cost","fee","pnl","reason")} for r in new][:20],
                       "halted": halted, "halt_flags": {k: st.get(k) for k in ("daily_loss_halted","drawdown_halted","stop_file")},
                       "report": report[-1500:]}).encode()
    t = str(int(time.time()))
    sig = hmac.new(SECRET_FILE.read_text().strip().encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(URL, data=body, method="POST", headers={"Content-Type": "application/json", "X-Kalshi-Bot-Signature": f"t={t},v1={sig}"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:
        print("notify failed:", type(e).__name__, file=sys.stderr)
if __name__ == "__main__":
    main()

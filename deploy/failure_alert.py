"""Phone alert when a scheduled job failed. systemd starts it through OnFailure=.

It uses only Python's standard library and nothing from the agent, so it still works when the agent
itself is broken. Usage: python3 deploy/failure_alert.py claude-trade-daily
"""
import json
import sqlite3
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WHAT = {
    "daily": "The evening run had a problem.",
    "execute": "The trading run had a problem. Some or all trades may be missing.",
    "review": "The weekend review or the weekly report failed.",
    "backup": "The database backup failed (USB stick or Google Drive).",
}


def read_topic(root: Path) -> str:
    for line in (root / ".env").read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("NTFY_TOPIC="):
            return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def no_predictions(root: Path) -> bool:
    """True if the newest screened session has no saved predictions."""
    conn = sqlite3.connect(f"{(root / 'data' / 'agent.db').as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        return not conn.execute(
            """SELECT EXISTS (SELECT 1 FROM predictions p JOIN claude_runs r ON r.id = p.claude_run_id
                              WHERE r.trading_date = (SELECT MAX(trade_date) FROM screens))""").fetchone()[0]
    finally:
        conn.close()


def build(root: Path, unit: str) -> tuple:
    job = unit.replace("claude-trade-", "")
    lines = [WHAT.get(job, f"The job {job} failed.")]
    if job == "daily":
        try:
            if no_predictions(root):
                lines.append("No predictions were saved for this trading day.")
        except Exception as e:                       # the alert must go out whatever is broken
            lines.append(f"The database could not be read ({type(e).__name__}).")
    title = f"Claude Trade: {job} failed"
    if (root / "STOP").exists():
        title = "Claude Trade: trading is STOPPED"
        lines.append("The STOP file is present, so no new orders are sent until you delete it.")
    lines.append(f"Details on the Pi: journalctl -u {unit} -n 50")
    return title, "\n".join(lines)


def send(topic: str, title: str, message: str, opener=urllib.request.urlopen) -> None:
    body = json.dumps({"topic": topic, "title": title, "message": message, "priority": 4, "tags": ["warning"]})
    opener(urllib.request.Request("https://ntfy.sh", data=body.encode("utf-8")), timeout=20).close()


if __name__ == "__main__":
    topic = read_topic(ROOT)
    if not topic:
        sys.exit("NTFY_TOPIC is not set; no alert sent")
    send(topic, *build(ROOT, sys.argv[1]))

"""Phone alerts through ntfy (https://ntfy.sh): install the ntfy app and subscribe to the topic
in NTFY_TOPIC. Only closed positions of portfolio D are sent, with their profit or loss.

An alert that cannot be sent is logged and never stops the agent.
"""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)

NTFY_SERVER = "https://ntfy.sh"


def send(topic: str, title: str, message: str, tags: str = "", session=requests) -> bool:
    if not topic:
        log.info("no NTFY_TOPIC set; alert not sent: %s", title)
        return False
    try:
        resp = session.post(f"{NTFY_SERVER}/{topic}", data=message.encode("utf-8"),
                            headers={"Title": title, "Tags": tags}, timeout=15)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        log.warning("alert not sent (%s): %s", type(e).__name__, title)
        return False


def closed_position(topic: str, symbol: str, ret: float, reason: str, session=requests) -> bool:
    """One alert per closed position: a win or a loss, before the 0.10% costs."""
    won = ret > 0
    title = f"{'WIN' if won else 'LOSS'} {symbol} {ret:+.2%}"
    return send(topic, title, f"Portfolio D closed {symbol}: {ret:+.2%}. Reason: {reason}",
                tags="chart_with_upwards_trend" if won else "chart_with_downwards_trend", session=session)

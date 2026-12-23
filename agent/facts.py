"""Company facts from SEC filings (EDGAR), one line per ticker for the daily prompt. Free, no key.

The SEC asks automated clients for a contact address, so this is off until SEC_CONTACT (an email
address of the owner's choice) is set in .env. It is sent to sec.gov only. Any problem here means
missing facts, never a failed day.

Only filings filed on or before the screened session count (no lookahead). Funds and most foreign
companies have no such data and are shown as "no SEC company data".
"""
from __future__ import annotations

import logging
import sqlite3
import time
from datetime import date

import requests

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
PAUSE_S = 0.15              # the SEC allows 10 requests per second
STALE_DAYS = 250            # older figures are not shown as if they were current
REPORT_FORMS = ("10-K", "10-Q", "20-F", "40-F")     # other papers repeat figures, sometimes 1000 times too large
# Totals first: for insurers and banks, "revenue from contracts" is only a small part.
REVENUE = ("Revenues", "RevenuesNetOfInterestExpense", "RevenueFromContractWithCustomerExcludingAssessedTax",
           "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet")
TAKEOVER_FORMS = ("SC 14D9", "SC14D9C", "SC TO-T", "SC TO-C", "DEFM14A", "PREM14A")
SHOWN_FORMS = ("8-K", "10-Q", "10-K", "S-3", "S-1", "424B5") + TAKEOVER_FORMS


def _rows(facts: dict, tag: str, unit: str, as_of: str) -> list[dict]:
    rows = facts.get("facts", {}).get("us-gaap", {}).get(tag, {}).get("units", {}).get(unit, [])
    return [r for r in rows if r.get("filed", "9999") <= as_of and r.get("form", "").startswith(REPORT_FORMS)]


def _days(row: dict) -> int:
    return (date.fromisoformat(row["end"]) - date.fromisoformat(row["start"])).days


def _latest(rows: list[dict]) -> dict | None:
    return max(rows, key=lambda r: (r["end"], r["filed"]), default=None)


def _year_before(rows: list[dict], row: dict) -> dict | None:
    """The same kind of period (same length) ending about a year earlier."""
    end = date.fromisoformat(row["end"])
    return _latest([r for r in rows if abs((end - date.fromisoformat(r["end"])).days - 365) <= 10
                    and abs(_days(r) - _days(row)) <= 10])


def last_12_months(rows: list[dict]) -> float | None:
    """Last full year + this year so far - the same part of last year."""
    rows = [r for r in rows if r.get("start")]
    year = _latest([r for r in rows if 350 <= _days(r) <= 380])
    if not year:
        return None
    so_far = _latest([r for r in rows if r["end"] > year["end"]
                      and abs((date.fromisoformat(r["start"]) - date.fromisoformat(year["end"])).days) <= 10])
    if not so_far:
        return year["val"]
    before = _year_before(rows, so_far)
    return year["val"] + so_far["val"] - before["val"] if before else None


def _money(v: float) -> str:
    size = abs(v)
    text = f"{size / 1e9:.2f}B" if size >= 1e9 else f"{size / 1e6:.0f}M"
    return f"-${text}" if v < 0 else f"${text}"


def _fresh(row: dict | None, as_of: str) -> bool:
    return row is not None and (date.fromisoformat(as_of) - date.fromisoformat(row["end"])).days <= STALE_DAYS


def summarize(company_facts: dict, submissions: dict, close: float | None, as_of: str) -> str:
    """The readable line for one company."""
    parts = []
    # Companies switch tags over the years: use the one with the newest figures (on a tie, the first).
    revenue = max((_rows(company_facts, t, "USD", as_of) for t in REVENUE),
                  key=lambda rows: max((r["end"] for r in rows), default=""))
    income = _rows(company_facts, "NetIncomeLoss", "USD", as_of)
    quarter = _latest([r for r in revenue if r.get("start") and 80 <= _days(r) <= 100])
    if _fresh(quarter, as_of):
        text = f"revenue in the quarter to {quarter['end']} {_money(quarter['val'])}"
        before = _year_before(revenue, quarter)
        if before and before["val"] > 0:
            text += f" ({quarter['val'] / before['val'] - 1:+.0%} on the year)"
        parts.append(text)
    fresh_income = _fresh(_latest(income), as_of)
    sales, profit = last_12_months(revenue) if _fresh(_latest(revenue), as_of) else None, \
        last_12_months(income) if fresh_income else None
    if profit is not None:
        parts.append(f"net income last 12 months {_money(profit)}")
    shares = _latest([r for r in _rows(company_facts, "WeightedAverageNumberOfDilutedSharesOutstanding", "shares", as_of)
                      if r.get("start")])
    if close and _fresh(shares, as_of) and shares["val"] > 0:
        cap = close * shares["val"]
        text = f"market value about {_money(cap)}"
        if sales and sales > 0:
            text += f", price/sales {cap / sales:.1f}"
        if profit and profit > 0:
            text += f", price/earnings {cap / profit:.0f}"
        parts.append(text)
    for tag, name in (("CashAndCashEquivalentsAtCarryingValue", "cash"), ("Liabilities", "total liabilities"),
                      ("StockholdersEquity", "equity")):
        row = _latest(_rows(company_facts, tag, "USD", as_of))
        if _fresh(row, as_of):
            parts.append(f"{name} {_money(row['val'])}")

    recent = submissions.get("filings", {}).get("recent", {})
    filings = [f for f in zip(recent.get("form", []), recent.get("filingDate", []), recent.get("items", []))
               if f[1] <= as_of]
    results = next((when for form, when, items in filings if form == "8-K" and "2.02" in (items or "")), None)
    if results:
        parts.append(f"last results published {results}")
    shown = [f"{form} {when}" for form, when, _ in filings if form in SHOWN_FORMS][:5]
    if shown:
        parts.append("recent filings: " + ", ".join(shown))
    cutoff = date.fromisoformat(as_of).toordinal() - 180
    deals = [f"{form} {when}" for form, when, _ in filings
             if form in TAKEOVER_FORMS and date.fromisoformat(when).toordinal() >= cutoff]
    if deals:
        parts.append("TAKEOVER OR MERGER PAPERS FILED: " + ", ".join(deals[:3]))
    return "; ".join(parts) or "no usable figures"


def block(conn: sqlite3.Connection, symbols: list[str], contact: str, as_of: str, session=None,
          sleep=time.sleep) -> str:
    """Facts for all symbols as prompt text, or "" when switched off or the SEC cannot be reached."""
    if not contact:
        return ""
    http = session or requests.Session()
    http.headers.update({"User-Agent": f"paper-trading-research {contact}"})

    def get(url: str) -> dict:
        sleep(PAUSE_S)
        r = http.get(url, timeout=30)
        r.raise_for_status()
        return r.json()

    try:
        ciks = {row["ticker"].upper(): int(row["cik_str"]) for row in get(TICKERS_URL).values()}
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("SEC ticker list not available: %s", type(e).__name__)
        return ""
    lines, found = [], 0
    for sym in symbols:
        cik = ciks.get(sym.upper().replace(".", "-"))
        text = "no SEC company data (fund or foreign company)"
        if cik:
            close = conn.execute("SELECT close FROM daily_bars WHERE symbol = ? AND adjustment = 'all' AND date <= ? "
                                 "ORDER BY date DESC LIMIT 1", (sym, as_of)).fetchone()
            try:
                submissions = get(SUBMISSIONS_URL.format(cik=cik))
                try:
                    company_facts = get(FACTS_URL.format(cik=cik))
                except requests.HTTPError:          # funds and some foreign filers have filings but no figures
                    company_facts = {}
                text = summarize(company_facts, submissions, close[0] if close else None, as_of)
                found += 1
            except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                log.warning("SEC data for %s failed: %s", sym, type(e).__name__)
                text = "not available today"
        lines.append(f"{sym}: {text}")
    return "\n".join(lines) if found else ""

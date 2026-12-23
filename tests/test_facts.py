import requests

from agent import db, facts

AS_OF = "2026-12-23"


def row(start, end, val, filed, form="10-Q"):
    r = {"end": end, "val": val, "filed": filed, "form": form}
    return {"start": start, **r} if start else r


def company():
    revenue = [row("2025-01-01", "2025-12-31", 800e6, "2026-02-20"), row("2025-01-01", "2025-09-30", 600e6, "2025-11-04"),
               row("2025-07-01", "2025-09-30", 200e6, "2025-11-04"), row("2026-01-01", "2026-09-30", 700e6, "2026-11-04"),
               row("2026-07-01", "2026-09-30", 250e6, "2026-11-04"),
               row("2026-10-01", "2026-12-20", 999e6, "2026-12-24")]                      # filed later: must stay invisible
    income = [row("2025-01-01", "2025-12-31", -20e6, "2026-02-20"), row("2025-01-01", "2025-09-30", -30e6, "2025-11-04"),
              row("2026-01-01", "2026-09-30", 40e6, "2026-11-04")]
    gaap = {"Revenues": {"units": {"USD": revenue}}, "NetIncomeLoss": {"units": {"USD": income}},
            "SalesRevenueNet": {"units": {"USD": [row("2015-01-01", "2015-12-31", 1e6, "2016-02-01")]}},
            "WeightedAverageNumberOfDilutedSharesOutstanding":
                {"units": {"shares": [row("2026-07-01", "2026-09-30", 50e6, "2026-11-04")]}},
            "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [row(None, "2026-09-30", 100e6, "2026-11-04"),
                                                                       row(None, "2020-12-31", 5e6, "2021-02-01")]}},
            "Liabilities": {"units": {"USD": [row(None, "2020-12-31", 5e6, "2021-02-01")]}}}   # stale
    return {"facts": {"us-gaap": gaap}}


def submissions(*filings):
    return {"filings": {"recent": {"form": [f[0] for f in filings], "filingDate": [f[1] for f in filings],
                                   "items": [f[2] for f in filings]}}}


def test_figures_are_computed_from_filings_known_at_the_time():
    text = facts.summarize(company(), submissions(("8-K", "2026-11-04", "2.02,9.01")), 36.0, AS_OF)
    assert "quarter to 2026-09-30 $250M (+25% on the year)" in text and "999" not in text
    assert "net income last 12 months $50M" in text                      # -20 + 40 - (-30)
    assert "market value about $1.80B, price/sales 2.0, price/earnings 36" in text      # sales 800 + 700 - 600
    assert "cash $100M" in text and "liabilities" not in text
    assert "last results published 2026-11-04" in text and "TAKEOVER" not in text


def test_only_official_reports_count():
    c = company()                                                        # as in FENC's 2026 proxy statement
    c["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"].append(
        row("2025-01-01", "2025-12-31", -20e9, "2026-04-28", form="DEF 14A"))
    assert "net income last 12 months $50M" in facts.summarize(c, {}, 36.0, AS_OF)


def test_total_revenue_wins_over_contract_revenue():
    c = company()                                                        # as for MetLife
    c["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": [
        row("2026-07-01", "2026-09-30", 9e6, "2026-11-04")]}}
    assert "$250M" in facts.summarize(c, {}, 36.0, AS_OF)


def test_takeover_papers_are_flagged_unless_old_or_in_the_future():
    assert "TAKEOVER OR MERGER PAPERS FILED: SC14D9C 2026-12-21" in facts.summarize(
        {}, submissions(("SC14D9C", "2026-12-21", "")), 16.9, AS_OF)
    assert "TAKEOVER" not in facts.summarize({}, submissions(("SC 14D9", "2026-12-24", ""), ("DEFM14A", "2026-01-05", "")),
                                             16.9, AS_OF)


class FakeSession:
    def __init__(self, pages):
        self.pages, self.headers, self.urls = pages, {}, []

    def get(self, url, timeout):
        self.urls.append(url)
        r = requests.Response()
        page = next((v for k, v in self.pages.items() if k in url), None)
        r.status_code = 200 if page is not None else 404
        r.json = lambda: page
        return r


def test_off_without_contact_and_never_fatal():
    conn, session = db.connect(":memory:"), FakeSession({})
    assert facts.block(conn, ["AAA"], "", AS_OF, session) == "" and session.urls == []
    assert facts.block(conn, ["AAA"], "someone@example.com", AS_OF, session, sleep=lambda s: None) == ""     # list missing


def test_block_covers_every_symbol():
    conn = db.connect(":memory:")
    conn.execute("INSERT INTO daily_bars (symbol, date, adjustment, close, fetched_at) VALUES ('BRK.B', ?, 'all', 36, 't')",
                 (AS_OF,))
    session = FakeSession({"company_tickers": {"0": {"ticker": "BRK-B", "cik_str": 7}, "1": {"ticker": "BAD", "cik_str": 8}},
                           "submissions/CIK0000000007": submissions(), "companyfacts/CIK0000000007": company()})
    lines = facts.block(conn, ["BRK.B", "BAD", "BUG"], "someone@example.com", AS_OF, session, sleep=lambda s: None).splitlines()
    assert lines[0].startswith("BRK.B: revenue in the quarter")
    assert lines[1] == "BAD: not available today" and "no SEC company data" in lines[2]
    assert "someone@example.com" in session.headers["User-Agent"]

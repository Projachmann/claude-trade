import pytest

from agent.alpaca import (
    AlpacaClient,
    AlpacaError,
    OrdersBlocked,
    RateLimiter,
    make_client_order_id,
)
from agent.config import PAPER_TRADING_URL
from tests.fake_alpaca import ConnectionErr, FakeResponse as R, FakeSession

KEY, SECRET = "key-id-123", "secret-value-456"
ORDER_BY_CID = ("GET", "/v2/orders:by_client_order_id")
POST_ORDER = ("POST", "/v2/orders")


def client(routes, stop=False):
    session = FakeSession(routes)
    sleeps = []
    c = AlpacaClient(KEY, SECRET, session=session, stop_check=lambda: stop,
                     rate_limiter=RateLimiter(max_calls=10_000), sleep=sleeps.append)
    return c, session, sleeps


# --- guard and auth ------------------------------------------------------------

def test_requests_only_go_to_paper_and_data_hosts():
    c, s, _ = client({("GET", "/v2/account"): [R(body={"status": "ACTIVE"})],
                      ("GET", "/v2/stocks/trades/latest"): [R(body={"trades": {}})]})
    c.get_account()
    c.get_latest_trades(["SPY"])
    assert [call["url"].split("/v2")[0] for call in s.calls] == [PAPER_TRADING_URL, "https://data.alpaca.markets"]


def test_unknown_base_url_refused():
    c, s, _ = client({})
    with pytest.raises(AlpacaError):
        c._request("GET", "https://api.alpaca.markets", "/v2/account")
    assert s.calls == []


def test_auth_headers_sent_but_never_in_errors():
    c, s, _ = client({("GET", "/v2/account"): [R(403, {"message": "forbidden"})]})
    with pytest.raises(AlpacaError) as e:
        c.get_account()
    assert s.calls[0]["headers"] == {"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET}
    assert KEY not in str(e.value) and SECRET not in str(e.value)
    assert e.value.status == 403


# --- retries -----------------------------------------------------------------------

def test_429_backs_off_then_succeeds():
    c, s, sleeps = client({("GET", "/v2/clock"): [R(429, {"message": "slow down"}), R(body={"is_open": False})]})
    assert c.get_clock() == {"is_open": False}
    assert len(s.calls) == 2 and len(sleeps) == 1 and sleeps[0] > 0


def test_server_errors_retried_then_given_up():
    c, s, sleeps = client({("GET", "/v2/clock"): [R(503, {"message": "down"})]})
    with pytest.raises(AlpacaError):
        c.get_clock()
    assert len(s.calls) == c.max_retries + 1
    assert sleeps == sorted(sleeps)  # backoff grows


def test_client_errors_not_retried():
    c, s, _ = client({("GET", "/v2/assets/XYZ"): [R(404, {"message": "not found"})]})
    with pytest.raises(AlpacaError):
        c.get_asset("XYZ")
    assert len(s.calls) == 1


def test_network_error_retried():
    c, s, _ = client({("GET", "/v2/clock"): [ConnectionErr("reset"), R(body={"is_open": True})]})
    assert c.get_clock()["is_open"] is True


# --- paging ------------------------------------------------------------------------

def test_bars_follow_next_page_token():
    pages = [
        R(body={"bars": {"AAPL": [{"t": "d1", "c": 1}]}, "next_page_token": "p2"}),
        R(body={"bars": {"AAPL": [{"t": "d2", "c": 2}], "MSFT": [{"t": "d1", "c": 3}]}, "next_page_token": None}),
    ]
    c, s, _ = client({("GET", "/v2/stocks/bars"): pages})
    bars = c.get_bars(["MSFT", "AAPL"], "2026-01-01", "2026-01-05")
    assert [b["t"] for b in bars["AAPL"]] == ["d1", "d2"]
    assert bars["MSFT"] == [{"t": "d1", "c": 3}]
    assert "page_token" not in s.calls[0]["params"]  # first page: no token sent
    assert s.calls[1]["params"]["page_token"] == "p2"
    assert s.calls[0]["params"]["adjustment"] == "all"


def test_many_symbols_split_into_batches():
    c, s, _ = client({("GET", "/v2/stocks/bars"): [R(body={"bars": {}, "next_page_token": None})]})
    c.get_bars([f"S{i}" for i in range(250)], "2026-01-01", "2026-01-05")
    assert len(s.calls) == 3
    assert all(len(call["params"]["symbols"].split(",")) <= 100 for call in s.calls)


def test_news_paging_stops_at_max_items():
    page = R(body={"news": [{"id": i} for i in range(50)], "next_page_token": "more"})
    c, s, _ = client({("GET", "/v1beta1/news"): [page]})
    assert len(c.get_news(["AAPL"], "2026-01-01", "2026-01-05", max_items=120)) == 120
    assert len(s.calls) == 3


def test_corporate_actions_grouped_and_paged():
    pages = [
        R(body={"corporate_actions": {"forward_splits": [{"symbol": "A"}]}, "next_page_token": "x"}),
        R(body={"corporate_actions": {"forward_splits": [{"symbol": "B"}], "name_changes": [{"old_symbol": "C"}]},
                "next_page_token": None}),
    ]
    c, _, _ = client({("GET", "/v1/corporate-actions"): pages})
    out = c.get_corporate_actions(["A", "B", "C"], "2026-01-01", "2026-01-05")
    assert len(out["forward_splits"]) == 2 and len(out["name_changes"]) == 1


def test_calendar_uses_v3_nyse():
    c, s, _ = client({("GET", "/v3/calendar/NYSE"): [R(body={"calendar": [{"date": "2026-12-24"}]})]})
    assert c.get_calendar("2026-12-23", "2026-12-30") == [{"date": "2026-12-24"}]


# --- orders --------------------------------------------------------------------------

def order_body(cid="2026-12-23-manual-SPY-buy", status="accepted"):
    return {"id": "uuid-1", "client_order_id": cid, "status": status}


def test_submit_order_sends_market_day_notional_once():
    c, s, _ = client({ORDER_BY_CID: [R(404, {"message": "not found"})], POST_ORDER: [R(body=order_body())]})
    out = c.submit_order(symbol="SPY", side="buy", notional=1, client_order_id="2026-12-23-manual-SPY-buy")
    assert out["status"] == "accepted"
    post = [x for x in s.calls if x["method"] == "POST"][0]
    assert post["json"] == {"symbol": "SPY", "side": "buy", "type": "market", "time_in_force": "day",
                            "client_order_id": "2026-12-23-manual-SPY-buy", "notional": "1.00"}
    assert post["url"].startswith(PAPER_TRADING_URL)


def test_rerun_returns_existing_order_without_posting():
    c, s, _ = client({ORDER_BY_CID: [R(body=order_body(status="filled"))]})
    out = c.submit_order(symbol="SPY", side="buy", notional=1, client_order_id="2026-12-23-manual-SPY-buy")
    assert out["status"] == "filled"
    assert s.count(*POST_ORDER) == 0


def test_post_server_error_is_not_retried_but_checked():
    c, s, _ = client({ORDER_BY_CID: [R(404, {"message": "nf"}), R(body=order_body())],
                      POST_ORDER: [R(500, {"message": "oops"})]})
    out = c.submit_order(symbol="SPY", side="buy", notional=1, client_order_id="2026-12-23-manual-SPY-buy")
    assert out["id"] == "uuid-1"
    assert s.count(*POST_ORDER) == 1


def test_post_network_error_without_order_raises_and_posts_once():
    c, s, _ = client({ORDER_BY_CID: [R(404, {"message": "nf"})], POST_ORDER: [ConnectionErr("reset")]})
    with pytest.raises(AlpacaError):
        c.submit_order(symbol="SPY", side="buy", notional=1, client_order_id="2026-12-23-manual-SPY-buy")
    assert s.count(*POST_ORDER) == 1


def test_rejected_order_raises_without_lookup_loop():
    c, s, _ = client({ORDER_BY_CID: [R(404, {"message": "nf"})],
                      POST_ORDER: [R(422, {"message": "insufficient buying power"})]})
    with pytest.raises(AlpacaError, match="insufficient"):
        c.submit_order(symbol="SPY", side="buy", notional=1, client_order_id="2026-12-23-manual-SPY-buy")
    assert s.count(*POST_ORDER) == 1 and s.count(*ORDER_BY_CID) == 1


def test_stop_file_blocks_before_any_request():
    c, s, _ = client({}, stop=True)
    with pytest.raises(OrdersBlocked):
        c.submit_order(symbol="SPY", side="buy", notional=1, client_order_id="x")
    assert s.calls == []


@pytest.mark.parametrize("kwargs", [
    {"side": "short", "notional": 1},
    {"side": "buy"},
    {"side": "buy", "notional": 1, "qty": 1},
    {"side": "buy", "notional": 0},
    {"side": "buy", "notional": -5},
    {"side": "buy", "qty": float("nan")},
])
def test_bad_order_arguments_rejected(kwargs):
    c, s, _ = client({})
    with pytest.raises(ValueError):
        c.submit_order(symbol="SPY", client_order_id="cid", **kwargs)
    assert s.calls == []


def test_qty_formatting():
    c, s, _ = client({ORDER_BY_CID: [R(404, {"message": "nf"})], POST_ORDER: [R(body=order_body())]})
    c.submit_order(symbol="SPY", side="sell", qty=0.0016, client_order_id="cid")
    assert [x for x in s.calls if x["method"] == "POST"][0]["json"]["qty"] == "0.0016"


def test_client_order_id_is_deterministic_and_valid():
    a = make_client_order_id("2026-12-23", "D", "BRK.B", "buy")
    assert a == make_client_order_id("2026-12-23", "D", "BRK.B", "buy")
    assert a != make_client_order_id("2026-12-23", "D", "BRK.B", "sell")
    assert a != make_client_order_id("2026-12-24", "D", "BRK.B", "buy")
    with pytest.raises(ValueError):
        make_client_order_id("2026-12-23", "D", "BAD SYMBOL", "buy")


# --- rate limiter ------------------------------------------------------------------

def test_rate_limiter_waits_when_window_full():
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    rl = RateLimiter(max_calls=3, period=60, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        rl.wait()
        now[0] += 1
    rl.wait()  # 4th call within the minute must wait
    assert sleeps and abs(sleeps[0] - 57) < 1e-9

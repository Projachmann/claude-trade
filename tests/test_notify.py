import requests

from agent import notify


class FakeSession:
    def __init__(self, fail=False):
        self.posts, self.fail = [], fail

    def post(self, url, data=None, headers=None, timeout=None):
        if self.fail:
            raise requests.ConnectionError("offline")
        self.posts.append({"url": url, "data": data.decode(), "headers": headers})
        return type("R", (), {"raise_for_status": lambda self: None})()


def test_win_alert():
    s = FakeSession()
    assert notify.closed_position("my-topic", "AAA", 0.031, "horizon 1w ended", session=s)
    post = s.posts[0]
    assert post["url"] == "https://ntfy.sh/my-topic"
    assert post["headers"]["Title"] == "WIN AAA +3.10%"
    assert "horizon 1w ended" in post["data"]


def test_loss_alert():
    s = FakeSession()
    notify.closed_position("t", "BBB", -0.02, "probability fell to 0.45", session=s)
    assert s.posts[0]["headers"]["Title"] == "LOSS BBB -2.00%"


def test_no_topic_sends_nothing():
    s = FakeSession()
    assert notify.closed_position("", "AAA", 0.01, "x", session=s) is False
    assert s.posts == []


def test_network_failure_never_raises():
    assert notify.closed_position("t", "AAA", 0.01, "x", session=FakeSession(fail=True)) is False

"""A stand-in for requests.Session that returns scripted responses and records calls."""
import json as jsonlib

import requests


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.content = b"" if body is None else jsonlib.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    """`routes` maps (METHOD, path) to a list of responses, served in order (last one repeats).
    A response may also be an exception instance, which is raised."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split(".markets", 1)[1]
        self.calls.append({"method": method, "url": url, "path": path, "params": params, "json": json,
                           "headers": headers})
        queue = self.routes.get((method, path))
        if not queue:
            raise AssertionError(f"unexpected call {method} {path}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def count(self, method, path):
        return sum(1 for c in self.calls if c["method"] == method and c["path"] == path)


ConnectionErr = requests.ConnectionError

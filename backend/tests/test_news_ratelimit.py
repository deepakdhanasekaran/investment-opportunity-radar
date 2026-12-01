import httpx
import pytest

from app.news import fetch


def test_429_backs_off_then_cools_down(monkeypatch):
    sleeps, calls = [], []
    monkeypatch.setattr(fetch.time, "sleep", sleeps.append)
    monkeypatch.setattr(fetch, "_blocked_until", 0.0)

    def handler(req):
        calls.append(req)
        return httpx.Response(429, headers={"Retry-After": "7"})

    c = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        fetch.fetch_news("SKF B", "SKF-B.ST", "SE", client=c)
    assert len(calls) == 3 and sleeps == [7, 7]
    with pytest.raises(RuntimeError, match="cooldown"):  # next symbol skips the network entirely
        fetch.fetch_news("Volvo", "VOLV-B.ST", "SE", client=c)
    assert len(calls) == 3


def test_404_not_retried(monkeypatch):
    monkeypatch.setattr(fetch, "_blocked_until", 0.0)
    calls = []
    c = httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(404)))
    with pytest.raises(RuntimeError):
        fetch.fetch_news("X", "X", "US", client=c)
    assert len(calls) == 1

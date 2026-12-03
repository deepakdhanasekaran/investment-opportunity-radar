"""Headline retrieval: Google News RSS (query = company name + ticker). Headlines are retrieval-only evidence;
publisher and link are kept so every claim can be traced. No official regulatory feeds (see docs/data-providers.md)."""
import hashlib
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from time import mktime
from urllib.parse import quote_plus

import feedparser
import httpx

log = logging.getLogger(__name__)
COOLDOWN_S = 15 * 60  # ponytail: global cooldown after repeated 429s; per-market if one locale gets throttled alone
_blocked_until = 0.0
MIN_GAP_S = 3.0  # ponytail: one request per 3s across all market threads; per-host token bucket if 429s persist
_gate = threading.Lock()
_last_req = 0.0


def _throttle() -> None:
    """Market scans run in parallel scheduler threads; serialise and space out hits to news.google.com."""
    global _last_req
    with _gate:
        wait = _last_req + MIN_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_req = time.monotonic()


@dataclass
class Article:
    title: str
    url: str
    publisher: str
    source_ts: datetime | None

    @property
    def url_hash(self) -> str:
        return hashlib.sha1(self.url.encode()).hexdigest()


def fetch_news(name: str, symbol: str, market: str, limit: int = 10, client: httpx.Client | None = None) -> list[Article]:
    q = quote_plus(f'"{name}" stock' if name else symbol)
    hl = {"SE": "sv&gl=SE&ceid=SE:sv", "IN": "en-IN&gl=IN&ceid=IN:en"}.get(market, "en-US&gl=US&ceid=US:en")
    url = f"https://news.google.com/rss/search?q={q}&hl={hl}"
    global _blocked_until
    if time.monotonic() < _blocked_until:  # Google rate-limited us recently: fail fast instead of prolonging the block
        raise RuntimeError("news fetch skipped: Google News rate limit cooldown")
    err: Exception | None = None
    for attempt in range(3):  # retry transient network errors (e.g. TLS handshake timeouts) and 429s with longer waits
        _throttle()
        try:
            r = (client or httpx).get(url, timeout=httpx.Timeout(20, connect=10), follow_redirects=True, headers={"User-Agent": "opportunity-radar/0.1"})
            r.raise_for_status()
            break
        except httpx.HTTPError as e:
            err = e
            code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            if code is not None and code < 500 and code != 429:
                break  # other 4xx won't fix itself
            if attempt < 2:
                ra = e.response.headers.get("Retry-After", "") if code == 429 else ""
                time.sleep(min(int(ra), 60) if ra.isdigit() else (10 if code == 429 else 0.5) * (attempt + 1))
    else:
        if isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 429:
            _blocked_until = time.monotonic() + COOLDOWN_S
            log.warning("Google News rate-limited; skipping news for %d min", COOLDOWN_S // 60)
        raise RuntimeError(f"news fetch failed after 3 attempts: {err}") from err
    if not r.is_success:
        raise RuntimeError(f"news fetch failed: {err}") from err
    out = []
    for e in feedparser.parse(r.text).entries[:limit]:
        ts = datetime.fromtimestamp(mktime(e.published_parsed), timezone.utc) if getattr(e, "published_parsed", None) else None
        out.append(Article(e.title, e.link, (getattr(e, "source", None) or {}).get("title", ""), ts))
    return out

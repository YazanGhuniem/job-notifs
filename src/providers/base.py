"""Shared HTTP session and provider registry."""

from __future__ import annotations

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

TIMEOUT = 25
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)


def make_session(retry_429: bool = True) -> requests.Session:
    """Pass retry_429=False when the caller handles rate limits itself —
    urllib3's few-second backoff is far too short for some hosts, and it
    raises RetryError before the caller ever sees the 429."""
    s = requests.Session()
    statuses = (500, 502, 503, 504) + ((429,) if retry_429 else ())
    retry = Retry(
        total=3,
        backoff_factor=1.0,
        status_forcelist=statuses,
        # A server-sent Retry-After is obeyed with no upper bound, so one
        # bad header can park a thread for many minutes and stall the whole
        # run. Use our own short backoff instead.
        respect_retry_after_header=False,
        allowed_methods=frozenset(["GET", "POST"]),
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({"User-Agent": UA, "Accept": "application/json"})
    return s


def clean(text: str | None) -> str:
    """Collapse whitespace and strip HTML tags from ATS description fields."""
    if not text:
        return ""
    import html
    import re

    text = re.sub(r"<[^>]+>", " ", html.unescape(text))
    return re.sub(r"\s+", " ", text).strip()


# Populated by src.providers.__init__
REGISTRY: dict[str, object] = {}

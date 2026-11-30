#!/usr/bin/env python3
"""Retries for transient network and HTTP failures.

One-shot fetches run early in long builds, so a single flaky response must not
fail the run. Every fetch goes through robust_response: transport errors and
HTTP 429 or 5xx responses wait out an exponential backoff and try again, up to
50 retries, then the last error is reraised. Other statuses (for example 404)
raise at once. Readiness polls with their own retry loops are the only fetches
that do not use it, since an inner retry budget would multiply the outer one.
"""

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
from beartype import beartype

logger = logging.getLogger(__name__)

MAX_RETRIES = 50
BASE_DELAY = 1.0
BACKOFF = 1.5
MAX_DELAY = 120.0


@beartype
def is_transient(exc: httpx.HTTPError) -> bool:
    """Whether exc is worth retrying: a transport failure, or HTTP 429 or 5xx."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or 500 <= exc.response.status_code < 600
    return isinstance(exc, httpx.TransportError)


@beartype
def backoff_delay(retry: int) -> float:
    """Wait before retry number retry (0-based): 1s, 1.5x each time, capped at 120s."""
    return min(MAX_DELAY, BASE_DELAY * (BACKOFF ** retry))


@beartype
def robust_response(getter: Callable[..., httpx.Response], url: str, **kwargs: Any) -> httpx.Response:
    """Fetch url with getter (httpx.get or a Client.get bound method) and raise for
    status inside the retry loop, so transient failures of either step are retried.
    Returns the checked response. Reraises the last error after 50 retries."""
    attempt = 0
    while True:
        try:
            response = getter(url, **kwargs)
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            if not is_transient(exc) or attempt >= MAX_RETRIES:
                raise
            delay = backoff_delay(attempt)
            logger.warning("fetch %s failed (%s), retry %d/%d in %.1fs", url, exc, attempt + 1, MAX_RETRIES, delay)
            time.sleep(delay)
            attempt += 1

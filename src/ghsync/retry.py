"""Exponential backoff with full jitter, as asked for by Google's rate-limit guide.

https://developers.google.com/health/rate-limits
"""
from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import TypeVar

import httpx

from .errors import ApiError

T = TypeVar("T")

# Google: "Avoid immediate retries". Full jitter can land on ~0 s, so keep a small floor.
MIN_DELAY = 0.25


def _retry_after(exc: Exception) -> float | None:
    value = getattr(exc, "retry_after", None)
    try:
        seconds = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return seconds if seconds is not None and 0 <= seconds < float("inf") else None


def is_retryable(exc: Exception) -> bool:
    """Only transient API errors and transport failures. AuthError is neither, so it is never retried."""
    if isinstance(exc, ApiError):
        return exc.retryable
    if isinstance(exc, (httpx.UnsupportedProtocol, httpx.ProxyError)):
        return False  # configuration mistakes: waiting does not help
    return isinstance(exc, httpx.TransportError)


def call_with_retry(
    fn: Callable[[], T],
    *,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    max_attempts: int = 5,
    base: float = 1.0,
    cap: float = 60.0,
) -> T:
    """Call `fn` up to `max_attempts` times and re-raise the last error unchanged.

    Delay before retry n (0-based) is uniform in [0, min(cap, base * 2**n)], floored at MIN_DELAY.
    `ApiError.retry_after` (seconds), if set, is a lower bound. A server asking for more than `cap`
    is not retried early: the error is raised and the next run picks the date up.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            if attempt + 1 >= max_attempts or not is_retryable(exc):
                raise
            asked = _retry_after(exc)
            if asked is not None and asked > cap:
                raise
            delay = max(MIN_DELAY, rng() * min(cap, base * 2**attempt))
            if asked is not None:
                delay = max(delay, asked)
        sleep(delay)
    raise AssertionError("unreachable")

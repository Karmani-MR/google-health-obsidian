import httpx
import pytest

import reliability_fakes  # noqa: F401  (puts src on the path)
from ghsync.errors import AccountNotLinkedError, ApiError, MissingScopeError, ReauthRequiredError
from ghsync.retry import MIN_DELAY, call_with_retry


def run(errors, **kw):
    """Fail with `errors` in turn, then return 'done'. Gives (result or error, calls, sleeps)."""
    left, sleeps, calls = list(errors), [], []

    def fn():
        calls.append(1)
        if left:
            raise left.pop(0)
        return "done"
    try:
        result = call_with_retry(fn, sleep=sleeps.append, rng=kw.pop("rng", lambda: 1.0), **kw)
    except Exception as e:
        result = e
    return result, len(calls), sleeps


def busy(after=None):
    e = ApiError("busy", status=429, retryable=True)
    if after is not None:
        e.retry_after = after
    return e


def test_backoff_doubles_and_is_capped():
    assert run([busy() for _ in range(5)], max_attempts=6, cap=5) == ("done", 6, [1, 2, 4, 5, 5])


def test_full_jitter_scales_with_rng_and_never_retries_at_once():
    assert run([busy(), busy()], rng=lambda: 0.5)[2] == [0.5, 1.0]
    assert run([busy()], rng=lambda: 0.0)[2] == [MIN_DELAY]


def test_gives_up_after_max_attempts_with_the_original_error():
    errors = [busy() for _ in range(9)]
    last = errors[2]
    result, calls, sleeps = run(errors, max_attempts=3)
    assert result is last and calls == 3 and len(sleeps) == 2


@pytest.mark.parametrize("error", [httpx.ConnectError("x"), httpx.ReadTimeout("x"),
                                   httpx.RemoteProtocolError("x")])
def test_transport_errors_are_retried(error):
    assert run([error])[:2] == ("done", 2)


@pytest.mark.parametrize("error", [
    ReauthRequiredError("x"), ApiError("bad", status=400), MissingScopeError("x", status=403),
    AccountNotLinkedError("x", status=400), httpx.UnsupportedProtocol("x"), ValueError("x"), KeyError("x"),
])
def test_everything_else_is_not_retried(error):
    assert run([error]) == (error, 1, [])


def test_retry_after_is_a_lower_bound():
    assert run([busy(20)])[2] == [20]
    assert run([busy("7")])[2] == [7]
    assert run([busy(0.1)])[2] == [1]
    assert run([busy("nonsense")])[2] == [1]
    assert run([busy(-5)])[2] == [1]


def test_retry_after_beyond_the_cap_is_left_to_the_next_run():
    result, calls, sleeps = run([busy(3600)])
    assert isinstance(result, ApiError) and calls == 1 and not sleeps

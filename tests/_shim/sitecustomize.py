"""Test-only. Put on PYTHONPATH of a child process, so the REAL ghsync entry points run unmodified while
every httpx request goes to the fake Google (QA_MOCK_URL) and the clock reads QA_NOW.
Production code has no hook for this, on purpose."""
import datetime as _dt
import os

_now = os.environ.get("QA_NOW")
if _now:
    _shift = _dt.datetime.fromisoformat(_now) - _dt.datetime.now(_dt.timezone.utc)
    _real = _dt.datetime

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, _real)

    class datetime(_real, metaclass=_Meta):
        @classmethod
        def now(cls, tz=None):
            t = _real.now(_dt.timezone.utc) + _shift
            return t.astimezone(tz) if tz else t.astimezone().replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return (_real.now(_dt.timezone.utc) + _shift).replace(tzinfo=None)

    _dt.datetime = datetime

_url = os.environ.get("QA_MOCK_URL")
if _url:
    import httpx

    _inner = httpx.HTTPTransport(trust_env=False)

    def _handle(self, request):
        routed = httpx.Request(request.method, _url + request.url.raw_path.decode(),
                               headers={**dict(request.headers), "host": "127.0.0.1",
                                        "x-original-url": str(request.url)},
                               content=request.read())
        return _real_handle(_inner, routed)

    _real_handle = httpx.HTTPTransport.handle_request
    httpx.HTTPTransport.handle_request = _handle

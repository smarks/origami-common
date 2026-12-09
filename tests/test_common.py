"""origami_common's framework-level utilities, tested in isolation."""

import json

import pytest
from django.core.cache import cache
from django.http import HttpRequest, JsonResponse
from django.test import RequestFactory

from origami_common.decorators import rate_limit
from origami_common.helpers import (
    _json_error,
    _parse_json_body,
    _permission_denied,
    _require_field,
)
from origami_common.mixins import ActivePageMixin


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _anon_request(path="/"):
    request = RequestFactory().get(path)
    request.user = type("Anon", (), {"is_authenticated": False, "pk": None})()
    return request


def test_rate_limit_allows_under_limit_then_blocks(wall_clock):
    # At the start of a window, so all of it is left to wait (#3).
    calls = {"count": 0}

    @rate_limit("test", max_requests=2, window_seconds=60)
    def view(request):
        calls["count"] += 1
        return JsonResponse({"ok": True})

    request = _anon_request()
    assert view(request).status_code == 200
    assert view(request).status_code == 200
    blocked = view(request)
    assert blocked.status_code == 429
    assert blocked["Retry-After"] == "60"
    assert calls["count"] == 2  # third call never reached the view


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _TtlCache:
    """A minimal cache that honours per-key TTL against a controllable clock,
    with incr() preserving the existing expiry the way real backends do -- enough
    to tell a fixed window (TTL set once) from a rolling one (TTL refreshed)."""

    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self._store: dict[str, tuple[int, float]] = {}

    def _live_value(self, key):
        item = self._store.get(key)
        if item is None:
            return None
        value, expires_at = item
        if self._clock.now >= expires_at:
            del self._store[key]
            return None
        return value

    def get(self, key, default=None):
        value = self._live_value(key)
        return default if value is None else value

    def set(self, key, value, timeout):
        self._store[key] = (value, self._clock.now + timeout)

    def add(self, key, value, timeout) -> bool:
        if self._live_value(key) is None:
            self._store[key] = (value, self._clock.now + timeout)
            return True
        return False

    def incr(self, key, delta: int = 1) -> int:
        value = self._live_value(key)
        if value is None:
            raise ValueError(f"'{key}' is not present or has expired")
        _old, expires_at = self._store[key]  # incr must NOT push the TTL forward
        self._store[key] = (value + delta, expires_at)
        return value + delta

    def touch(self, key, timeout) -> bool:
        value = self._live_value(key)
        if value is None:
            return False
        self._store[key] = (value, self._clock.now + timeout)
        return True


def test_rate_limit_is_a_fixed_window_that_resets_not_a_rolling_one(monkeypatch):
    # #311: steady sub-limit traffic must not be throttled. With a rolling window
    # (TTL refreshed each request) the counter never expires while requests keep
    # coming, so it climbs to the cap and over-throttles. A fixed window anchored
    # on the first request expires on schedule and lets the count reset.
    clock = _FakeClock()
    fake_cache = _TtlCache(clock)
    from origami_common import decorators

    monkeypatch.setattr(decorators, "cache", fake_cache)
    # The window is read from the clock (#3); t=1000 starts a 10 s window.
    monkeypatch.setattr(
        decorators,
        "time",
        type("_Time", (), {"time": staticmethod(lambda: clock.now)}),
        raising=False,
    )

    @decorators.rate_limit("fixed", max_requests=3, window_seconds=10)
    def view(request):
        return JsonResponse({"ok": True})

    request = _anon_request()
    assert view(request).status_code == 200  # t=0,  count 1
    clock.advance(4)
    assert view(request).status_code == 200  # t=4,  count 2
    clock.advance(4)
    assert view(request).status_code == 200  # t=8,  count 3 (at the cap)
    clock.advance(3)
    # t=11: the window opened at t=0 has elapsed. A fixed window resets, so this is
    # allowed; a rolling window would still hold count 3 and wrongly return 429.
    assert view(request).status_code == 200


def test_json_error_and_permission_denied():
    err = _json_error("nope", status=418)
    assert err.status_code == 418
    assert json.loads(err.content) == {"error": "nope"}
    assert _permission_denied().status_code == 403


def test_parse_json_body_success_and_failure():
    request = HttpRequest()
    request._body = b'{"field": "value"}'
    data, error = _parse_json_body(request)
    assert error is None
    assert data == {"field": "value"}

    bad = HttpRequest()
    bad._body = b"not json"
    data, error = _parse_json_body(bad)
    assert data == {}
    assert error.status_code == 400

    not_object = HttpRequest()
    not_object._body = b"[1, 2, 3]"
    data, error = _parse_json_body(not_object)
    assert error.status_code == 400


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b'{"field": "\xff"}', id="invalid-utf-8"),
        pytest.param(("[" * 100_000).encode(), id="nesting-too-deep"),
        pytest.param(("1" * 5000).encode(), id="integer-past-the-digit-limit"),
    ],
)
def test_parse_json_body_refuses_what_json_cannot_read(body):
    # #2: each of these raised past the JSONDecodeError handler, a 500.
    request = HttpRequest()
    request._body = body
    data, error = _parse_json_body(request)
    assert data == {}
    assert error.status_code == 400
    assert json.loads(error.content) == {"error": "Invalid JSON"}


def test_require_field():
    value, error = _require_field({"name": "x"}, "name")
    assert value == "x" and error is None

    value, error = _require_field({"name": "  "}, "name")
    assert value is None and error.status_code == 400

    value, error = _require_field({}, "name", "custom message")
    assert json.loads(error.content)["error"] == "custom message"


def test_active_page_mixin_injects_context():
    class Base:
        def get_context_data(self, **kwargs):
            return dict(kwargs)

    class View(ActivePageMixin, Base):
        active_page = "home"

    assert View().get_context_data()["active_page"] == "home"

    class NoActive(ActivePageMixin, Base):
        pass

    assert "active_page" not in NoActive().get_context_data()


# Issue #3: the windows a decorated view is held to, on the cache backends the
# origami apps run. DatabaseCache has no incr() of its own: Django's base incr()
# writes the count back with set() and the cache's default timeout, so a fixed
# window that relies on incr() keeping add()'s expiry rolls forward there with
# every request. These drive the decorator on a clock the test moves, for both a
# backend whose incr() keeps the expiry and one whose incr() does not.

CACHE_BACKENDS = {
    "locmem": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "database": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "origami_common_test_cache",
    },
}

#: Whole seconds since the epoch, at the start of a 60-second window.
WINDOW_START = 1_800_000_000


class _WallClock:
    """Whole seconds since the epoch that move only when a test says so."""

    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> float:
        return float(self.now)

    def advance(self, seconds: int) -> None:
        self.now += seconds

    def aware(self):
        from datetime import UTC, datetime

        return datetime.fromtimestamp(self.now, tz=UTC)


@pytest.fixture(params=sorted(CACHE_BACKENDS))
def wall_clock(request, settings, monkeypatch):
    """A clock every time read the decorator and the cache make goes by, with
    ``CACHES["default"]`` set to the backend the test is parametrized on."""
    import time

    import django.core.cache.backends.base as base_backend
    import django.core.cache.backends.db as db_backend
    import django.core.cache.backends.locmem as locmem_backend
    from django.core.management import call_command

    from origami_common import decorators

    settings.CACHES = {"default": CACHE_BACKENDS[request.param]}
    if request.param == "database":
        request.getfixturevalue("db")
        call_command("createcachetable", verbosity=0)
    clock = _WallClock(WINDOW_START)

    class _Time:
        """``time`` with ``time()`` read from the clock."""

        def __getattr__(self, name):
            return getattr(time, name)

        def time(self) -> float:
            return clock()

    monkeypatch.setattr(base_backend, "time", _Time())
    monkeypatch.setattr(locmem_backend, "time", _Time())
    monkeypatch.setattr(db_backend, "tz_now", clock.aware)
    # raising=False: a decorator that reads no clock of its own is still run.
    monkeypatch.setattr(decorators, "time", _Time(), raising=False)
    cache.clear()
    yield clock
    cache.clear()


def test_steady_use_under_the_limit_is_never_refused(wall_clock):
    @rate_limit("steady", max_requests=5, window_seconds=60)
    def view(request):
        return JsonResponse({"ok": True})

    request = _anon_request()
    # Four requests a window, one every 15 s, for five windows: under the limit
    # in every window, four times it in all.
    for request_number in range(1, 21):
        assert view(request).status_code == 200, f"request {request_number}"
        wall_clock.advance(15)


def test_a_burst_is_refused_until_its_window_ends(wall_clock):
    @rate_limit("burst", max_requests=5, window_seconds=60)
    def view(request):
        return JsonResponse({"ok": True})

    request = _anon_request()
    for _ in range(5):
        assert view(request).status_code == 200
    refused = view(request)
    assert refused.status_code == 429
    assert refused["Retry-After"] == "60"

    # Retry-After counts down to the window's end, and a client that waits
    # that long is served.
    wall_clock.advance(59)
    refused = view(request)
    assert refused.status_code == 429
    assert refused["Retry-After"] == "1"
    assert json.loads(refused.content)["retry_after"] == 1

    wall_clock.advance(1)
    assert view(request).status_code == 200


class _KeyGoneOnceCache:
    """The test cache, except that the first ``incr()`` finds its key gone, as
    when a cache past its MAX_ENTRIES culls it between ``add()`` and
    ``incr()``: it deletes the key and raises as Django's backends do (#5)."""

    def __init__(self) -> None:
        self.incr_failures_left = 1

    def __getattr__(self, name):
        return getattr(cache, name)

    def incr(self, key, delta: int = 1) -> int:
        if self.incr_failures_left:
            self.incr_failures_left -= 1
            cache.delete(key)
            raise ValueError(f"Key '{key}' not found")
        return cache.incr(key, delta)


def test_a_key_gone_before_incr_counts_the_request_as_the_first(
    wall_clock, monkeypatch
):
    from origami_common import decorators

    gone_once = _KeyGoneOnceCache()
    monkeypatch.setattr(decorators, "cache", gone_once)

    @decorators.rate_limit("culled", max_requests=2, window_seconds=60)
    def view(request):
        return JsonResponse({"ok": True})

    request = _anon_request()
    # Served, not a 500, and counted: the window is seeded again at 1.
    assert view(request).status_code == 200
    assert gone_once.incr_failures_left == 0
    window_key = f"rate_limit:culled:ip_127.0.0.1:{WINDOW_START // 60}"
    assert cache.get(window_key) == 1
    # The count carries on from there, so the limit still holds.
    assert view(request).status_code == 200
    refused = view(request)
    assert refused.status_code == 429
    assert refused["Retry-After"] == "60"
    # And the re-seeded key ends with its window.
    wall_clock.advance(60)
    assert view(request).status_code == 200

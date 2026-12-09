import time
from functools import wraps

from django.core.cache import cache
from django.http import JsonResponse


def rate_limit(key_prefix: str, max_requests: int = 30, window_seconds: int = 60):
    """
    Rate limit decorator for views.

    Uses Django's cache to track request counts per user/IP.
    Returns 429 Too Many Requests if limit exceeded.

    Args:
        key_prefix: String prefix for cache key (e.g., "ajax_profile")
        max_requests: Maximum requests allowed in window
        window_seconds: Time window in seconds
    """

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            # Build cache key from user ID or IP
            if request.user.is_authenticated:
                identifier = f"user_{request.user.pk}"
            else:
                identifier = f"ip_{request.META.get('REMOTE_ADDR', 'unknown')}"

            # Fixed windows aligned to the clock, each counted under a key of
            # its own: the window's number is part of the key. A window's count
            # then ends with its window, whatever the backend does to the key's
            # expiry. The expiry only clears old keys away. It used to carry the
            # window: the key was the same for every window, seeded by add()
            # with the window as its timeout and bumped by incr() (#311).
            # DatabaseCache and FileBasedCache have no incr() of their own, and
            # Django's base incr() writes the count back with set() and the
            # cache's default timeout, so on them every request moved the expiry
            # out and the window rolled: steady use under the limit was refused,
            # and a burst stayed refused long after Retry-After (#3).
            now = int(time.time())
            window_number, seconds_into_window = divmod(now, window_seconds)
            cache_key = f"rate_limit:{key_prefix}:{identifier}:{window_number}"
            cache.add(cache_key, 0, window_seconds)
            try:
                current = cache.incr(cache_key)
            except ValueError:
                # The key went between add() and incr(): a cache past its
                # MAX_ENTRIES culled it while writing, another process cleared
                # the cache, or it expired. incr() raises for a missing key,
                # which was a 500 (#5). Seed the window again with this request
                # and count on from 1. Under a race that undercounts by any
                # requests seeded meanwhile, the same non-atomic count as #1.
                cache.set(cache_key, 1, window_seconds)
                current = 1
            # Base incr() leaves the cache's default timeout on the key, which
            # may be shorter than the window (the count would restart inside
            # it) or None (the key would never go); hold it to the window.
            cache.touch(cache_key, window_seconds)

            if current > max_requests:
                retry_after = window_seconds - seconds_into_window
                response = JsonResponse(
                    {
                        "error": "Rate limit exceeded. Please try again later.",
                        "retry_after": retry_after,
                    },
                    status=429,
                )
                response["Retry-After"] = str(retry_after)
                return response

            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator

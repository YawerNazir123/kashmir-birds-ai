"""Per-IP rate limiting for the expensive / public POST endpoints.

No new dependency: this uses Django's own cache (the LocMemCache
declared in settings.py). The site runs a single gunicorn worker
on the Render free tier, so a process-local cache is shared by
every request the site serves; if the worker count ever grows
above one, switch CACHES to a shared backend or the limits stop
being shared across workers.

Why rate limiting matters here:
- /identify/ runs a 200 MB ONNX model on a 512 MB worker. One
  POST costs seconds of CPU; an unthrottled flood would starve
  real visitors and keep the free tier awake doing junk work.
- /login/ takes sign-up POSTs as well as sign-ins. django-axes
  (5 failed sign-ins = 1 hour lockout) only watches
  authenticate() calls, so it never throttles account-creation
  spam; this decorator counts every login POST.
- /contact/ writes to the database with no CAPTCHA, so it is the
  site's easiest spam target.

Only POSTs are counted. GETs -- the form pages, the field guide,
the bird pages -- stay freely viewable, and Googlebot never POSTs,
so indexing is untouched.

The client IP is the LAST entry of X-Forwarded-For (the address
Render's proxy appended -- the one a visitor cannot spoof), falling
back to REMOTE_ADDR. django-axes reads the same header first-entry;
the difference is deliberate: for a lockout bucket a spoofed
first entry only hurts the spoofer, but for a rate-limit bucket a
spoofed first entry would let an attacker mint a fresh bucket per
request and dodge the limit entirely.
"""

from functools import wraps

from django.core.cache import cache
from django.http import HttpResponse


def _client_ip(request):
    """Real client IP behind Render's proxy."""
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded_for:
        # 'spoofed-ip, real-ip' (or just 'real-ip'): the last entry
        # is the one Render's proxy appended.
        return forwarded_for.split(',')[-1].strip()
    return request.META.get('REMOTE_ADDR', '')


def rate_limit_post(limit, period_seconds, scope):
    """Decorator: at most ``limit`` POSTs per ``period_seconds`` per IP.

    Fixed window, counted in the cache. Over the limit, the request
    is answered 429 with a Retry-After header and the view never
    runs -- so an over-limit identify POST costs no model inference
    and an over-limit login POST costs no database write.
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if request.method != 'POST':
                return view_func(request, *args, **kwargs)
            key = f'ratelimit:{scope}:{_client_ip(request)}'
            # add() only stores when the key is absent, so the
            # window's expiry is set once, when the window opens.
            cache.add(key, 0, timeout=period_seconds)
            try:
                count = cache.incr(key)
            except ValueError:
                # Key expired between add() and incr(): start a
                # fresh window with this request counted.
                cache.set(key, 1, timeout=period_seconds)
                count = 1
            if count > limit:
                response = HttpResponse(
                    'Too many requests. Please wait a little while '
                    'and try again.',
                    status=429,
                )
                response['Retry-After'] = str(period_seconds)
                return response
            return view_func(request, *args, **kwargs)
        return _wrapped
    return decorator

"""Login gate, security headers and AI-scraper blocking for the
Kashmir Birds AI site.

The home page (landing), the bird field guide (birds database,
gallery and every bird detail page), the About and Contact pages
and the crawler files (/sitemap.xml, /robots.txt) are public, so
search engines can index the 745 bird pages and a first-time
visitor can see what the site offers before signing up. The AI
Identify tool is public too, so anyone can try it without an
account. Account pages still require a signed-in user;
unauthenticated visitors are redirected to /login/?next=<path>.

Unknown paths are NOT login-gated: they fall through so Django
returns a real 404 instead of redirecting every typo to /login/.
"""

from urllib.parse import quote

from django.conf import settings
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import Resolver404, resolve


EXEMPT_EXACT_PATHS = ('/', '/admin', '/sitemap.xml', '/robots.txt', '/identify/')
EXEMPT_PREFIXES = (
    '/login/',
    '/logout/',
    '/admin/',
    '/static/',
    '/media/',
    '/bird-images/',
    '/favicon.ico',
    # Public field guide: the birds database listing, the gallery
    # and every bird detail page (/bird/<id>/). '/bird/' does not
    # match '/birds/' (different 6th character), so both are needed.
    '/birds/',
    '/gallery/',
    '/bird/',
    # Public pages: anyone can read what the site offers before
    # signing up. The AI Identify tool is public too.
    '/about/',
    '/contact/',
)


class LoginRequiredMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if path in EXEMPT_EXACT_PATHS or path.startswith(EXEMPT_PREFIXES):
            return self.get_response(request)
        if not request.user.is_authenticated:
            # Only real pages get the login redirect. An unknown
            # path has no view at all, so let it through and let
            # Django return a 404 instead of hiding it behind
            # /login/ (which also hid it from search engines).
            try:
                resolve(path)
            except Resolver404:
                return self.get_response(request)
            login_url = getattr(settings, 'LOGIN_URL', '/login/')
            return redirect(f'{login_url}?next={quote(path, safe="/")}')
        return self.get_response(request)


# ---------------------------------------------------------------------------
# AI-training crawler blocking
# ---------------------------------------------------------------------------
# Lowercase substrings of the User-Agent header that identify
# crawlers which harvest pages to train AI models (OpenAI, Anthropic,
# Common Crawl, Meta, Apple, Perplexity, Google's AI-training
# crawler, ByteDance, DuckDuckGo's AI crawler). Matched requests get
# a 403 before they reach a view, the database or the ONNX model.
#
# Deliberately NOT in this list:
# - Googlebot, Bingbot and other search crawlers: they match the
#   'User-agent: * Allow: /' rule in robots.txt and must keep full
#   access to /, /robots.txt and /sitemap.xml (Search Console
#   indexing). Google-Extended IS listed: it is Google's separate
#   AI-training crawler, not Googlebot, and blocking it does not
#   affect search indexing.
# - Uptime / keep-awake pings: they are not crawlers and their
#   User-Agents (curl, UptimeRobot, ...) match nothing here.
# - Empty or missing User-Agent: allowed through, so a monitoring
#   check that sends no UA is never locked out.
#
# robots.txt alone is only a polite request -- well-behaved bots
# obey it, scrapers ignore it. This middleware is the enforcement
# half: the same bots get a 403 even when they ignore robots.txt.
AI_SCRAPER_UA_TOKENS = (
    'gptbot',            # OpenAI training crawler
    'chatgpt-user',      # OpenAI ChatGPT browsing fetcher
    'oai-searchbot',     # OpenAI search crawler
    'claudebot',         # Anthropic training crawler
    'claude-web',        # Anthropic web fetcher
    'anthropic-ai',      # Anthropic crawler token
    'ccbot',             # Common Crawl (feeds AI training sets)
    'cohere-ai',         # Cohere training crawler
    'meta-externalagent',    # Meta AI training crawler
    'meta-externalfetcher',  # Meta link-preview / AI fetcher
    'applebot-extended',     # Apple AI-training crawler
    'perplexitybot',     # Perplexity training crawler
    'perplexity-user',   # Perplexity user-triggered fetcher
    'google-extended',   # Google AI-training crawler (NOT Googlebot)
    'bytespider',        # ByteDance training crawler
    'duckassistbot',     # DuckDuckGo AI crawler
)


class BlockAiScrapersMiddleware:
    """403 known AI-training crawlers, whatever they ask for.

    Runs early in the middleware stack (right after
    SecurityMiddleware) so a blocked bot costs the site almost
    nothing: no view, no database query, no model inference.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user_agent = request.META.get('HTTP_USER_AGENT', '').lower()
        if user_agent and any(
            token in user_agent for token in AI_SCRAPER_UA_TOKENS
        ):
            return HttpResponseForbidden(
                'Automated AI training crawlers are not allowed '
                'on this site.'
            )
        return self.get_response(request)


class SecurityHeadersMiddleware:
    """Extra security headers on every response.

    Permissions-Policy disables camera, microphone and geolocation:
    the site uses none of them.

    Content-Security-Policy is ENFORCED (since 2026-12-04; it used
    to be Report-Only). Enforcing became possible once the two
    inline scripts (login tab switching, identify drag-and-drop
    preview) and the login page's inline styles moved to static
    files, and the identify result-card stagger delay became CSS
    classes -- so no page needs 'unsafe-inline' any more.

    What the policy allows, and why each source is there:
    - script-src 'self': all JavaScript is the site's own static
      files (including Django admin's). Verified against Django
      6.0.8: its admin templates contain no inline scripts or
      inline event handlers, and none of its 84 admin JS files
      uses eval() or new Function(). One exception: the admin
      changelist template (admin/change_list.html) contains a
      single inline <style> block that sets the first-column
      width. The enforced CSP blocks it, so that column falls
      back to the browser default width -- cosmetic only, and
      accepted rather than weakening the policy.
    - style-src 'self' + cdnjs: the site's own CSS plus the Font
      Awesome stylesheet from cdnjs.cloudflare.com.
    - font-src 'self' + cdnjs: Font Awesome's webfonts come from
      the same cdnjs host as its stylesheet.
    - img-src 'self' data:: bird photos and hero images are
      same-origin (/static/, /bird-images/, /media/); data: is
      needed for the identify page's client-side photo preview
      (FileReader) and the server-rendered preview data URI.
      The old Unsplash background URL in style.css was dead CSS
      (overridden by a later .hero rule using the local hero.jpg)
      and has been removed, so no image host needs allowing.
    - connect-src 'self': the site makes no cross-origin fetches.
    - frame-ancestors 'none': the site must never be framed
      (matches X-Frame-Options: DENY from Django).
    - form-action 'self': forms only ever post back to this site.
    - base-uri 'self' and object-src 'none': no <base> tricks,
      no plugins (Flash/Java) anywhere.
    """

    CSP_ENFORCE = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' https://cdnjs.cloudflare.com; "
        "font-src 'self' https://cdnjs.cloudflare.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'"
    )
    PERMISSIONS_POLICY = 'camera=(), microphone=(), geolocation=()'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response['Permissions-Policy'] = self.PERMISSIONS_POLICY
        response['Content-Security-Policy'] = self.CSP_ENFORCE
        return response

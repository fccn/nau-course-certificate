"""
Renders a certificate URL to PDF or image bytes using Playwright/Chromium.

This module replaces the previous ``pdfkit``/``imgkit`` (wkhtmltopdf-based)
rendering, see https://github.com/fccn/nau-technical/issues/879.

The ``options`` dict accepted by :func:`render_pdf` and :func:`render_image`
follows the same shape produced by
``CourseCertificateToBase.generate_options()``: a merge of the
``custom-header`` list of ``(name, value)`` tuples (used for the LMS
authentication/force-html header and ``Accept-Language``) with the
``pdfkit-*``/``imgkit-*`` meta tag values (with the prefix already stripped).
The actual translation of those options into Playwright kwargs is done in
:mod:`nau.course.certificate.render_options`.
"""
import logging
import time
from typing import Optional
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from nau.course.certificate.browser_manager import get_browser, run_in_browser_thread
from nau.course.certificate.request_policy import BlockedNavigationError, RequestPolicy
from nau.course.certificate.render_options import (
    build_pdf_options,
    build_screenshot_options,
    build_screenshot_viewport,
    get_zoom_factor,
)

logger = logging.getLogger(__name__)

# How long to wait for the page (and its sub-resources) to finish loading
# before rendering, in milliseconds.
_NAVIGATION_TIMEOUT_MS = 60000

_MAX_REDIRECTS = 5
_REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)

# A request that fails to connect (a DNS timeout, a connection reset, ...) is tried again, since an
# asset that can't be loaded is left out of the certificate, and the result is cached. Only
# idempotent requests are repeated, and only for errors that a new attempt can fix: not for a
# timeout, nor for a permanent DNS failure, nor when the page or the context is already closed.
_FETCH_ATTEMPTS = 3
_FETCH_RETRY_DELAY_SECONDS = 0.5
_RETRIED_METHODS = ("GET", "HEAD")
_TRANSIENT_CONNECTION_ERRORS = (
    "ECONNRESET", "ECONNREFUSED", "ECONNABORTED", "EAI_AGAIN", "ETIMEDOUT", "EPIPE",
    "EHOSTUNREACH", "ENETUNREACH", "socket hang up",
)

# Viewport used for the initial navigation when rendering an image. It's
# deliberately narrower/shorter than any real certificate template so the
# page's true "natural" (unconstrained) content size can be measured from the
# resulting overflow, see :func:`_measure_natural_size`. It's resized to the
# actual required size (via ``Page.set_viewport_size()``) before the
# screenshot is taken.
_PROBE_VIEWPORT = {"width": 200, "height": 100}


def _extract_custom_headers(options: dict) -> dict:
    """
    Convert the ``custom-header`` list of ``(name, value)`` tuples (see
    ``CourseCertificateToBase.generate_options()``) into a plain dict suitable
    for ``BrowserContext.set_extra_http_headers()``.
    """
    return dict(options.get("custom-header", []))


def _is_transient_connection_error(error: PlaywrightError) -> bool:
    message = str(error)
    return not isinstance(error, PlaywrightTimeoutError) and any(
        transient in message for transient in _TRANSIENT_CONNECTION_ERRORS
    )


def _fetch_with_retries(route, url: str):
    attempts = _FETCH_ATTEMPTS if route.request.method in _RETRIED_METHODS else 1
    for attempt in range(1, attempts + 1):
        try:
            return route.fetch(url=url, max_redirects=0, timeout=_NAVIGATION_TIMEOUT_MS)
        except PlaywrightError as error:
            if attempt == attempts or not _is_transient_connection_error(error):
                raise
            logger.warning("Fetching %s failed (%s), trying again", url, str(error).partition("\n")[0][:120])
            time.sleep(_FETCH_RETRY_DELAY_SECONDS * attempt)


def _fetch_following_allowed_redirects(route, policy: RequestPolicy):
    """
    Fetch the routed request, following its redirects here instead of letting
    Chromium do it: the redirects of a request that was continued or fulfilled
    aren't routed again, so the policy would never see where they lead.

    Raises:
        BlockedNavigationError: if a hop of the redirect chain isn't allowed.
    """
    url = route.request.url
    for _ in range(_MAX_REDIRECTS + 1):
        response = _fetch_with_retries(route, url)
        location = response.headers.get("location")
        if response.status not in _REDIRECT_STATUS_CODES or not location:
            return response
        url = urljoin(url, location)
        if not policy.is_allowed(url):
            raise BlockedNavigationError(url)
    raise BlockedNavigationError("Too many redirects")


def _apply_request_policy(context, policy: RequestPolicy) -> list:
    """
    Abort every request of ``context`` that ``policy`` doesn't allow, including
    each hop of a redirect, and never open a real WebSocket connection.

    Returns a list that collects the URLs of the blocked main-frame navigations,
    so the caller can tell a page that was redirected away from one that only
    lost a sub-resource.

    The page sees the final response of a redirect chain under the URL it
    asked for, which is fine for the LMS certificate page and its assets.

    Playwright runs the most recently registered route first, so a route that
    has to answer a request to a host that the policy blocks (like one served
    in-process) must be registered after this function is called.
    """
    blocked_navigations = []

    def handle(route):
        request = route.request
        blocked_url = None
        if policy.is_allowed(request.url):
            try:
                route.fulfill(response=_fetch_following_allowed_redirects(route, policy))
                return
            except BlockedNavigationError as error:
                blocked_url = str(error)
            except Exception:
                logger.warning("Failed to fetch %s", request.url, exc_info=True)
                route.abort("failed")
                return
        logger.warning("Blocked request to %s", blocked_url or request.url)
        if request.is_navigation_request() and request.frame.parent_frame is None:
            blocked_navigations.append(blocked_url or request.url)
        route.abort("blockedbyclient")

    context.route("**/*", handle)
    # A handler that never calls `connect_to_server()` answers the WebSocket
    # itself, so nothing leaves the browser. Closing it from the handler
    # would hang the page load.
    context.route_web_socket("**/*", lambda web_socket: None)
    return blocked_navigations


def _measure_natural_size(page) -> tuple:
    """
    Measure the page's natural (unconstrained) content size in CSS pixels.

    wkhtmltoimage's default behaviour (when no explicit ``--width``/
    ``--height`` is given, as is the case for every real certificate
    template) is to auto-size the output image to the page's own content
    size rather than to any fixed browser-like viewport. Chromium/Playwright
    has no equivalent "auto width" mode: the page is always laid out against
    a fixed viewport, so a certificate template designed for a fixed print
    size (e.g. A4 landscape) ends up left-aligned inside whatever viewport is
    used, leaving unwanted whitespace if that viewport is wider than the
    design.

    To replicate wkhtmltoimage's behaviour, the page must first be navigated
    with a viewport narrower/shorter than any real certificate template (see
    :data:`_PROBE_VIEWPORT`), forcing the (fixed-size) certificate design to
    overflow it; the resulting ``scrollWidth``/``scrollHeight`` on the root
    element then reveals the content's true natural size, regardless of the
    probe viewport's own size.

    Constraint / assumption: this technique only works because every current
    certificate template has a fixed-size, non-responsive design (a
    print-oriented layout with no responsive CSS breakpoints, e.g. no
    percentage-based widths or media queries that change layout based on
    viewport size) -- so its ``scrollWidth``/``scrollHeight`` is the same
    regardless of which viewport it's measured from, including the small
    :data:`_PROBE_VIEWPORT` used here. If a future certificate template
    became responsive (e.g. its content reflowed/resized based on viewport
    width), this function would instead report the *probe viewport's* size
    (or some responsive layout computed from it) rather than the template's
    true intended size, silently breaking the image dimensions. Any such
    template would need a different sizing strategy (e.g. an explicit
    width/height meta tag consulted here instead of measuring the DOM).
    """
    size = page.evaluate(
        "() => ({width: document.documentElement.scrollWidth,"
        " height: document.documentElement.scrollHeight})"
    )
    return float(size["width"]), float(size["height"])


def _render(url: str, headers: dict, render_fn, viewport=None, device_scale_factor=None, policy: Optional[RequestPolicy] = None):
    """
    Open a new isolated browser context/page navigated to ``url`` with the
    given extra HTTP ``headers``, call ``render_fn(page)`` to produce the
    output bytes, and make sure the context is always closed afterwards.

    The page's CSS media type is emulated as ``print`` before rendering,
    matching wkhtmltopdf/wkhtmltoimage's behaviour: the certificate template's
    ``@media print`` rules (see ``lms/static/certificates/sass/_print.scss``
    in edx-platform) hide the "you earned a certificate" banner and other
    chrome that should not appear in the generated PDF/image, only the
    certificate itself.

    Runs on the single dedicated browser thread (see
    ``browser_manager.run_in_browser_thread``), since Playwright's sync API
    objects can only be used from the OS thread that created them.

    When ``policy`` is given, the page can only load what it allows, see
    :mod:`nau.course.certificate.request_policy`. A page whose own navigation
    is blocked (e.g. redirected to an internal host) raises
    :class:`BlockedNavigationError`.
    """
    return run_in_browser_thread(
        _render_on_browser_thread, url, headers, render_fn, viewport, device_scale_factor, policy
    )


def _render_on_browser_thread(url, headers, render_fn, viewport, device_scale_factor, policy=None):
    browser = get_browser()
    # Service workers would answer requests without going through the policy.
    context_kwargs = {"extra_http_headers": headers, "service_workers": "block"}
    if viewport is not None:
        context_kwargs["viewport"] = viewport
    if device_scale_factor is not None:
        context_kwargs["device_scale_factor"] = device_scale_factor
    context = browser.new_context(**context_kwargs)
    try:
        blocked_navigations = _apply_request_policy(context, policy) if policy else []
        page = context.new_page()
        # "load" (rather than "networkidle") is intentional: the real
        # certificate template's page-load, background/logo images, fonts
        # and stylesheets are all requested directly from the initial HTML
        # (verified by inspecting every request the page makes), with no
        # further script-driven/lazy-loaded network activity afterwards, so
        # waiting for the "load" event alone is already sufficient for a
        # complete, correctly-styled render. "networkidle" (which additionally
        # waits for ≤2 in-flight connections for 500ms) was measured to be
        # about 2x slower against the real template for no rendering benefit,
        # and would be unnecessarily fragile against any future long-lived
        # connection (e.g. analytics beacons, websockets) on the page,
        # risking hitting `_NAVIGATION_TIMEOUT_MS` for no reason.
        try:
            page.goto(url, wait_until="load", timeout=_NAVIGATION_TIMEOUT_MS)
        except Exception:
            if blocked_navigations:
                raise BlockedNavigationError(
                    "The page navigated to a blocked URL: {}".format(blocked_navigations[0])
                )
            raise
        if blocked_navigations:
            raise BlockedNavigationError(
                "The page navigated to a blocked URL: {}".format(blocked_navigations[0])
            )
        page.emulate_media(media="print")
        return render_fn(page)
    finally:
        context.close()


def render_pdf(url: str, options: dict, policy: Optional[RequestPolicy] = None) -> bytes:
    """
    Render the given URL to a PDF byte array.

    Args:
        url (str): The certificate page URL to render.
        options (dict): Merged ``custom-header`` + ``pdfkit-*`` options, as
            produced by ``CourseCertificateToBase.generate_options()``.
        policy (RequestPolicy): Which URLs the page may load, unrestricted
            when ``None``. Always pass one for pages that aren't trusted.

    Returns:
        bytes: The rendered PDF file content.
    """
    logger.info("Rendering PDF with Playwright for URL: {}".format(url))
    headers = _extract_custom_headers(options)
    pdf_options = build_pdf_options(options)

    return _render(url, headers, lambda page: page.pdf(**pdf_options), policy=policy)


def render_image(url: str, options: dict, policy: Optional[RequestPolicy] = None) -> bytes:
    """
    Render the given URL to an image byte array (PNG or JPEG).

    Args:
        url (str): The certificate page URL to render.
        options (dict): Merged ``custom-header`` + ``imgkit-*`` options, as
            produced by ``CourseCertificateToBase.generate_options()``.
        policy (RequestPolicy): Same as in :func:`render_pdf`.

    Returns:
        bytes: The rendered image file content.
    """
    logger.info("Rendering image with Playwright for URL: {}".format(url))
    headers = _extract_custom_headers(options)
    zoom_factor = get_zoom_factor(options)

    def _do_render(page):
        # Replicate wkhtmltoimage's auto-width/height behaviour: measure the
        # page's real content size, then resize the viewport to it (instead
        # of rendering into an arbitrary fixed-size viewport, which would
        # leave whitespace around/clip a fixed-size certificate design).
        natural_width, natural_height = _measure_natural_size(page)
        viewport = build_screenshot_viewport(options, natural_width, natural_height)
        page.set_viewport_size({
            "width": round(viewport["width"]),
            "height": round(viewport["height"]),
        })
        screenshot_options = build_screenshot_options(options, natural_width, natural_height)
        return page.screenshot(**screenshot_options)

    # `zoom` is emulated with Playwright's native `device_scale_factor`: a
    # pure output-resolution multiplier that leaves CSS layout untouched
    # (unlike injecting a CSS `zoom` style, which was found to distort the
    # page's layout/overflow instead of just increasing output resolution).
    return _render(
        url,
        headers,
        _do_render,
        viewport=_PROBE_VIEWPORT,
        device_scale_factor=zoom_factor if zoom_factor and zoom_factor != 1.0 else None,
        policy=policy,
    )

"""
Tests that a certificate page can't make Chromium reach hosts that the
request policy doesn't allow (https://github.com/fccn/nau-technical/issues/1176).

An "LMS" and an "internal service" are two HTTP servers on this machine: the
LMS is addressed as ``localhost`` (allowed), the internal service by its IP
address ``127.0.0.1`` (not allowed, like ``cms:8000`` or ``172.22.1.x``).
"""
import collections
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from nau.course.certificate.browser_manager import close_browser, get_browser, run_in_browser_thread
from nau.course.certificate.certificate_renderer import (
    _apply_request_policy,
    _fetch_following_allowed_redirects,
    _render_on_browser_thread,
    render_image,
    render_pdf,
)
from nau.course.certificate.request_policy import BlockedNavigationError, RequestPolicy


class _Server:
    def __init__(self, handler_factory):
        self.hits = []
        self.headers = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                server.hits.append(self.path)
                server.headers.append(self.headers)
                status, headers, body = handler_factory(self)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def internal():
    server = _Server(lambda request: (200, {"Content-Type": "text/plain"}, b"internal secret"))
    yield server
    server.close()


@pytest.fixture(autouse=True)
def _close_browser_after_each_test():
    yield
    close_browser()


def _lms(page_for_internal):
    def handler(request):
        if request.path.startswith("/page"):
            return 200, {"Content-Type": "text/html"}, page_for_internal.encode()
        if request.path == "/redirect":
            return 302, {"Location": page_for_internal}, b""
        if request.path == "/hop":
            return 302, {"Location": "/page"}, b""
        return 404, {}, b""

    return _Server(handler)


@pytest.fixture
def lms_for():
    servers = []

    def make(page_or_location):
        server = _lms(page_or_location)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def _policy(lms):
    return RequestPolicy("http://localhost:{}".format(lms.port))


def test_a_page_cannot_load_sub_resources_from_an_internal_host(internal, lms_for):
    internal_url = "http://127.0.0.1:{}".format(internal.port)
    lms = lms_for(
        """<html><body>
        <img src="{0}/img.png">
        <iframe src="{0}/frame"></iframe>
        <link rel="stylesheet" href="{0}/style.css">
        <script>
          fetch("{0}/fetch").catch(() => {{}});
          try {{ new WebSocket("ws://127.0.0.1:{1}/ws"); }} catch (e) {{}}
        </script>
        <p>certificate</p></body></html>""".format(internal_url, internal.port)
    )

    pdf = render_pdf("http://localhost:{}/page".format(lms.port), {}, _policy(lms))

    assert pdf.startswith(b"%PDF-")
    assert internal.hits == []


def test_a_page_that_redirects_to_an_internal_host_is_not_rendered(internal, lms_for):
    lms = lms_for("http://127.0.0.1:{}/heartbeat".format(internal.port))

    with pytest.raises(BlockedNavigationError):
        render_pdf("http://localhost:{}/redirect".format(lms.port), {}, _policy(lms))

    assert internal.hits == []


def test_a_page_that_navigates_the_top_frame_to_an_internal_host_is_not_rendered(internal, lms_for):
    lms = lms_for(
        '<html><body><script>location.href = "http://127.0.0.1:{}/x";</script></body></html>'.format(
            internal.port
        )
    )

    with pytest.raises(BlockedNavigationError):
        render_image("http://localhost:{}/page".format(lms.port), {}, _policy(lms))

    assert internal.hits == []


def test_the_lms_pages_are_still_rendered(lms_for):
    lms = lms_for("<html><body><p>certificate</p></body></html>")

    image = render_image("http://localhost:{}/page".format(lms.port), {}, _policy(lms))

    assert image.startswith(b"\xff\xd8\xff")
    assert lms.hits == ["/page"]


def test_a_sub_resource_that_redirects_to_an_internal_host_is_not_loaded(internal):
    secret = "http://127.0.0.1:{}/secret.png".format(internal.port)
    page = b'<html><body><img src="/image-redirect"><p>certificate</p></body></html>'

    def handler(request):
        if request.path == "/page":
            return 200, {"Content-Type": "text/html"}, page
        if request.path == "/image-redirect":
            return 302, {"Location": secret}, b""
        return 404, {}, b""

    lms = _Server(handler)
    try:
        pdf = render_pdf("http://localhost:{}/page".format(lms.port), {}, _policy(lms))
    finally:
        lms.close()

    assert pdf.startswith(b"%PDF-")
    assert lms.hits == ["/page", "/image-redirect"]
    assert internal.hits == []


@pytest.mark.parametrize("registered_after_the_policy, loaded", [(True, True), (False, False)])
def test_only_a_route_registered_after_the_policy_can_answer_a_blocked_url(lms_for, registered_after_the_policy, loaded):
    """
    Playwright runs the most recently registered route first. A route that has
    to answer requests to a host the policy blocks (like an in-process image)
    must be registered after `_apply_request_policy`.
    """
    lms = lms_for('<html><body><img id="i" src="http://blocked.example.test/answer.svg"></body></html>')
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'

    def answer(route):
        route.fulfill(status=200, content_type="image/svg+xml", body=svg)

    def image_width():
        context = get_browser().new_context()
        try:
            if not registered_after_the_policy:
                context.route("**/answer.svg", answer)
            _apply_request_policy(context, _policy(lms))
            if registered_after_the_policy:
                context.route("**/answer.svg", answer)
            page = context.new_page()
            page.goto("http://localhost:{}/page".format(lms.port), wait_until="load")
            return page.evaluate("document.getElementById('i').naturalWidth")
        finally:
            context.close()

    assert (run_in_browser_thread(image_width) > 0) is loaded


def test_redirects_inside_the_allowed_hosts_are_followed(lms_for):
    lms = lms_for("<html><body><p>certificate</p></body></html>")

    pdf = render_pdf("http://localhost:{}/hop".format(lms.port), {}, _policy(lms))

    assert pdf.startswith(b"%PDF-")
    assert lms.hits == ["/hop", "/page"]


def test_the_custom_headers_reach_the_lms(lms_for):
    lms = lms_for("<html><body><p>certificate</p></body></html>")
    options = {"custom-header": [("X-NAU-Certificate-force-html", "True"), ("Accept-Language", "pt-pt")]}

    render_pdf("http://localhost:{}/page".format(lms.port), options, _policy(lms))

    assert lms.headers[0]["X-NAU-Certificate-force-html"] == "True"
    assert lms.headers[0]["Accept-Language"] == "pt-pt"


def _route_that_fails(error, failures: int, method: str = "GET"):
    response = MagicMock(status=200, headers={})
    route = MagicMock()
    route.request.url = "http://localhost:1/asset.png"
    route.request.method = method
    route.fetch.side_effect = [error] * failures + [response]
    return route, response


def _fetch(route):
    return _fetch_following_allowed_redirects(route, RequestPolicy("http://localhost:1"))


@pytest.mark.parametrize("message", [
    "Route.fetch: socket hang up",
    "Route.fetch: getaddrinfo EAI_AGAIN uploads.static.prod.nau.fccn.pt",
    "Route.fetch: read ECONNRESET",
    "Route.fetch: connect ECONNREFUSED 10.0.0.1:443",
    "Route.fetch: connect ECONNABORTED",
    "Route.fetch: connect EHOSTUNREACH 10.0.0.1:443",
    "Route.fetch: connect ENETUNREACH 10.0.0.1:443",
    "Route.fetch: write EPIPE",
])
@patch("nau.course.certificate.certificate_renderer.time.sleep")
def test_a_request_that_fails_to_connect_is_tried_again(_sleep, message):
    route, response = _route_that_fails(PlaywrightError(message), failures=2)

    assert _fetch(route) is response
    assert route.fetch.call_count == 3


@patch("nau.course.certificate.certificate_renderer.time.sleep")
def test_a_request_that_keeps_failing_raises_after_the_last_attempt(_sleep):
    route, _ = _route_that_fails(PlaywrightError("Route.fetch: socket hang up"), failures=3)

    with pytest.raises(PlaywrightError):
        _fetch(route)

    assert route.fetch.call_count == 3


@pytest.mark.parametrize("error", [
    PlaywrightTimeoutError("Route.fetch: Timeout 60000ms exceeded."),
    PlaywrightTimeoutError("Route.fetch: connect ETIMEDOUT"),
    PlaywrightError("Route.fetch: Request context disposed."),
    PlaywrightError("Route.fetch: getaddrinfo ENOTFOUND does-not-exist.example.test"),
    PlaywrightError("Route.fetch: Invalid URL"),
    PlaywrightError(""),
])
@patch("nau.course.certificate.certificate_renderer.time.sleep")
def test_an_error_that_a_new_attempt_cannot_fix_is_not_tried_again(sleep, error):
    route, _ = _route_that_fails(error, failures=1)

    with pytest.raises(PlaywrightError):
        _fetch(route)

    assert route.fetch.call_count == 1
    sleep.assert_not_called()


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
@patch("nau.course.certificate.certificate_renderer.time.sleep")
def test_a_request_that_is_not_idempotent_is_never_repeated(_sleep, method):
    route, _ = _route_that_fails(PlaywrightError("Route.fetch: socket hang up"), failures=1, method=method)

    with pytest.raises(PlaywrightError):
        _fetch(route)

    assert route.fetch.call_count == 1


def _flaky_lms(page: bytes, dropped: dict):
    """
    An LMS whose first request to each path in ``dropped`` is closed without an answer, like a
    connection reset, and which counts the requests it receives per method and path.
    """
    hits = collections.Counter()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status, headers, body):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self):
            hits[(self.command, self.path)] += 1
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            if self.path in dropped and hits[(self.command, self.path)] <= dropped[self.path]:
                self.connection.close()
                return
            if self.path.startswith("/page"):
                self._answer(200, {"Content-Type": "text/html"}, page)
            elif self.path == "/slow":
                time.sleep(2)
                self._answer(200, {"Content-Type": "text/plain"}, b"")
            elif self.path == "/asset.svg":
                svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'
                self._answer(200, {"Content-Type": "image/svg+xml"}, svg)
            else:
                self._answer(200, {"Content-Type": "text/plain"}, b"ok")

        do_GET = do_POST = _handle

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, hits


def _render_in_browser(server, render_fn):
    return run_in_browser_thread(
        _render_on_browser_thread,
        "http://localhost:{}/page".format(server.server_address[1]),
        {},
        render_fn,
        None,
        None,
        RequestPolicy("http://localhost:{}".format(server.server_address[1])),
    )


def test_an_image_whose_first_connection_is_dropped_is_still_rendered():
    page = b'<html><body><img id="i" src="/asset.svg"></body></html>'
    server, hits = _flaky_lms(page, dropped={"/asset.svg": 1})
    try:
        width = _render_in_browser(server, lambda p: p.evaluate("document.getElementById('i').naturalWidth"))
    finally:
        server.shutdown()

    assert width > 0
    assert hits[("GET", "/asset.svg")] == 2


def test_a_post_of_the_page_is_not_sent_again_after_a_dropped_connection():
    # The image keeps the page loading, so the POST is made while the render is still running.
    page = b"<html><body><script>fetch('/post', {method: 'POST', body: 'payload'}).catch(() => {})</script><img src=\"/slow\"></body></html>"
    server, hits = _flaky_lms(page, dropped={"/post": 1})
    try:
        _render_in_browser(server, lambda p: p.title())
    finally:
        server.shutdown()

    assert hits[("POST", "/post")] == 1

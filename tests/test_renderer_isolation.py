"""
Tests that a certificate page can't make Chromium reach hosts that the
request policy doesn't allow (https://github.com/fccn/nau-technical/issues/1176).

An "LMS" and an "internal service" are two HTTP servers on this machine: the
LMS is addressed as ``localhost`` (allowed), the internal service by its IP
address ``127.0.0.1`` (not allowed, like ``cms:8000`` or ``172.22.1.x``).
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from nau.course.certificate.browser_manager import close_browser, get_browser, run_in_browser_thread
from nau.course.certificate.certificate_renderer import _apply_request_policy, render_image, render_pdf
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

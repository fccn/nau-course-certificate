"""
Decides which URLs the headless Chromium may load while rendering a certificate.

The certificate page is served by the LMS and includes content written by
course teams, and Chromium runs its JavaScript from inside the cluster network.
Without a policy, such a page could make the browser read internal services
(``http://cms:8000/``, the Elasticsearch nodes, ...) from a network position
the Internet doesn't have. See https://github.com/fccn/nau-technical/issues/1176.

Only requests to the LMS and to a short list of static/S3 hosts are allowed.
Everything else is blocked: other hosts, IP addresses that aren't explicitly
listed (private, loopback and link-local ones included), non-default ports and
schemes like ``file:`` or ``ftp:``. It applies to every hop of a redirect too.
"""
import fnmatch
import ipaddress
import re
from typing import Iterable, Optional
from urllib.parse import urlparse

# The LMS certificate ``verify_uuid`` is 32 lowercase hex characters, the same
# shape the edge (Traefik) accepts.
_CERTIFICATE_PATH_RE = re.compile(r"certificates/[0-9a-f]{32}/?")
_LANGUAGE_RE = re.compile(r"[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})*")

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Handled by the browser itself, they never reach the network.
_LOCAL_SCHEMES = ("data", "blob", "about")


class InvalidCertificatePath(ValueError):
    """The requested path isn't the path of an issued certificate."""


class BlockedNavigationError(Exception):
    """The certificate page itself was redirected or navigated outside the policy."""


def validate_certificate_path(path: str) -> str:
    """
    Return ``path`` if it is ``certificates/<32 hex chars>`` (optionally with a
    trailing slash), otherwise raise :class:`InvalidCertificatePath`.
    """
    if not _CERTIFICATE_PATH_RE.fullmatch(path):
        raise InvalidCertificatePath("Not a certificate path: {!r}".format(path))
    return path


def is_valid_language(language: str) -> bool:
    return bool(_LANGUAGE_RE.fullmatch(language))


def _normalize_host(host: str) -> str:
    return host.lower().rstrip(".")


def host_of(url: Optional[str]) -> str:
    """Lower-case host name of ``url``, or an empty string."""
    if not url:
        return ""
    try:
        return _normalize_host(urlparse(url).hostname or "")
    except ValueError:
        return ""


class RequestPolicy:
    """
    Allowlist of the hosts Chromium may talk to.

    Args:
        lms_url: Public URL of the LMS. Its host is always allowed, and so is
            its port when it isn't 80/443.
        allowed_hosts: Extra hosts, like the static assets and S3 hosts. An
            entry is an exact host name (``rgw.nau.fccn.pt``) or a wildcard for
            its sub-domains (``*.rgw.nau.fccn.pt``). IP addresses must be listed
            explicitly, a wildcard never matches them.
    """

    def __init__(self, lms_url: str, allowed_hosts: Optional[Iterable[str]] = None):
        lms_host = host_of(lms_url)
        if not lms_host:
            raise ValueError("Invalid LMS URL: {!r}".format(lms_url))
        self._allowed_ports = {80, 443}
        lms_port = urlparse(lms_url).port
        if lms_port:
            self._allowed_ports.add(lms_port)
        self._hosts = {lms_host}
        self._wildcards = []
        for host in allowed_hosts or []:
            host = _normalize_host(str(host).strip())
            if host.startswith("*."):
                self._wildcards.append(host)
            elif host:
                self._hosts.add(host)

    @staticmethod
    def _is_ip_address(host: str) -> bool:
        try:
            ipaddress.ip_address(host.strip("[]"))
            return True
        except ValueError:
            return False

    def _is_allowed_host(self, host: str) -> bool:
        if host in self._hosts:
            return True
        if self._is_ip_address(host):
            return False
        return any(fnmatch.fnmatchcase(host, pattern) for pattern in self._wildcards)

    def is_allowed(self, url: str) -> bool:
        try:
            parsed = urlparse(url)
            scheme = parsed.scheme.lower()
            if scheme in _LOCAL_SCHEMES:
                return True
            if scheme not in _DEFAULT_PORTS:
                return False
            port = parsed.port or _DEFAULT_PORTS[scheme]
            host = _normalize_host(parsed.hostname or "")
        except ValueError:
            return False
        return bool(host) and port in self._allowed_ports and self._is_allowed_host(host)

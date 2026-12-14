"""Helper functions for the RSS tile.

Most of this is copied from plone.app.portlets.portlets.rss.
We will probably put a version of this in plone.base, and then we can import
it from there.
"""

from html import unescape
from logging import getLogger
from plone.app.standardtiles import PloneMessageFactory as _
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError
from urllib3.exceptions import NameResolutionError
from urllib3.exceptions import NewConnectionError
from urllib3.util.connection import allowed_gai_family
from urllib3.util.connection import create_connection
from urllib.parse import urljoin
from urllib.parse import urlsplit
from zope.interface import Invalid

import ipaddress
import os
import requests
import socket
import sys

# Try downloading at most this amount of bytes:
MAXIMUM_RSS_FEED_SIZE_BYTES = int(os.getenv("MAXIMUM_RSS_FEED_SIZE_BYTES", 1000000))

# Follow at most this number of redirects when downloading a feed.
MAXIMUM_RSS_FEED_REDIRECTS = 3

# Read the response in pieces of this size.  This is not the size limit.
_READ_CHUNK_SIZE = 65536

logger = getLogger(__name__)


def _normal_url_validator(value):
    """Validate that this is a 'normal', external url.

    It should be safe for a visitor to click on.  Of course it could lead to
    a malicious site: we have no way of checking that.
    But at least this must be no javascript url, file url, etc.

    This is used by the '_rss_feed_url_validator' function below,
    which needs to be stricter than this one.

    This function either returns True, or raises Invalid.

    We only return True if the value is good to be used unchanged.
    For example if the value might be fine but there is a space in front:
    we raise Invalid.
    """
    if not value:
        # nothing to validate
        return True
    if value != value.strip():
        raise Invalid(_("URL not accepted"))
    if len(value.splitlines()) > 1:
        raise Invalid(_("URL not accepted"))

    # lowercase for easier checking
    url = value.lower()
    parsed = urlsplit(url)
    scheme = parsed.scheme
    domain = parsed.netloc
    if not scheme:
        # We don't support relative urls, and we don't need to support
        # //example.org
        raise Invalid(_("URL not accepted"))
    if scheme not in ("https", "http"):
        raise Invalid(_("URL not accepted"))

    if not domain:
        # Example: https:example.org
        # When we redirect to this, some browsers fail,
        # others happily go to example.org.
        raise Invalid(_("URL not accepted"))

    # Someone may be doing tricks with escaped html code.
    unescaped_url = unescape(url)
    if unescaped_url != url:
        # Check the unescaped url, then continue checking the current url.
        _normal_url_validator(unescaped_url)

    return True


def _rss_feed_url_validator(value):
    """Validator for RSS feed urls.

    We do not want file:// urls.
    This opens up security issues.
    There are actually more possible problems, so we take over some logic
    from Products.isurlinportal.

    Really this is a validator that we should use for any url that the Plone
    Site itself may make a request to.
    """
    if not value:
        # nothing to validate
        return True
    # lowercase for easier checking
    url = value.lower()

    # The normal url validator already does some basic checks.
    _normal_url_validator(url)

    # We want to go further than that.
    domain = urlsplit(url).netloc

    # We don't want to be used as a port checker.
    if ":" in domain:
        raise Invalid(_("URL not accepted"))

    # We don't want to allow an external visitor to indirectly request
    # content from localhost, or similar, like backend.
    if "." not in domain:
        raise Invalid(_("URL not accepted"))
    if "host.docker.internal" in domain:
        raise Invalid(_("URL not accepted"))

    # Only proper domain names, not IP addresses.
    # We don't want to allow access to private IP addresses.  We could
    # explicitly check the defined ranges, but really it should be fine
    # to only allow proper domain names.
    try:
        [int(part) for part in domain.split(".")]
    except ValueError:
        # At least one part is not an integer.
        pass
    else:
        # All parts are integers.
        raise Invalid(_("URL not accepted"))

    # Someone may be doing tricks with escaped html code.
    unescaped_url = unescape(url)
    if unescaped_url != url:
        # Check the unescaped url, then continue checking the current url.
        _rss_feed_url_validator(unescaped_url)

    return True


def _is_valid_feed_url(url):
    try:
        return _rss_feed_url_validator(url)
    except Invalid:
        return False


def _safe_link(link):
    """Return the link if it is safe for a visitor to click on, else '#'."""
    try:
        _normal_url_validator(link)
    except Invalid:
        # We don't want JavaScript links in here.
        logger.warning("Refusing to use link from RSS feed %r", link)
        return "#"
    return link


def _is_allowed_address(address):
    """Is this IP address one that we may connect to?

    Only allow global addresses, so no loopback, private, link-local (which
    includes the cloud metadata service on 169.254.169.254), shared, reserved
    or multicast addresses.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        # For example an IPv6 address with a scope id, like "fe80::1%eth0".
        # Such addresses are link-local anyway.
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        # "::ffff:127.0.0.1" is 127.0.0.1.  Older Pythons do not check this.
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class ForbiddenAddressError(NewConnectionError):
    """The host resolves to an address that we do not want to connect to."""


class _GlobalOnlyConnectionMixin:
    """Mixin for urllib3 connections that only connect to global addresses.

    Checking the host name in the url is not enough: the DNS of any domain
    can point to an internal address.  So we check the addresses that
    the host name resolves to, at the moment we connect, and then connect to
    exactly the address that we checked.  So this costs no extra DNS lookup,
    and the name cannot resolve to a different address in between.

    TLS is not affected: the certificate is still checked against the host
    name from the url.
    """

    def _new_conn(self):
        host = self._dns_host
        if host.startswith("["):
            host = host.strip("[]")
        try:
            infos = socket.getaddrinfo(
                host, self.port, allowed_gai_family(), socket.SOCK_STREAM
            )
        except socket.gaierror as e:
            raise NameResolutionError(self.host, self, e) from e
        addresses = [info[4][0] for info in infos]
        if not addresses:
            raise NewConnectionError(self, f"Could not resolve {self.host}")
        forbidden = [
            address for address in addresses if not _is_allowed_address(address)
        ]
        if forbidden:
            # Refuse the host if any of its addresses is forbidden.
            raise ForbiddenAddressError(
                self,
                f"Refusing to connect to {self.host}: it resolves to "
                f"non-public address(es) {', '.join(forbidden)}",
            )
        err = None
        for address in addresses:
            try:
                # This is an IP address, so this does no new DNS lookup.
                sock = create_connection(
                    (address, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except socket.timeout as e:
                # On Python 3.10+ this is the same as TimeoutError.
                err = ConnectTimeoutError(
                    self,
                    f"Connection to {self.host} timed out. "
                    f"(connect timeout={self.timeout})",
                )
                err.__cause__ = e
            except OSError as e:
                err = NewConnectionError(
                    self, f"Failed to establish a new connection: {e}"
                )
                err.__cause__ = e
            else:
                sys.audit("http.client.connect", self, self.host, self.port)
                return sock
        raise err


class _GlobalOnlyHTTPConnection(_GlobalOnlyConnectionMixin, HTTPConnection):
    pass


class _GlobalOnlyHTTPSConnection(_GlobalOnlyConnectionMixin, HTTPSConnection):
    pass


class _GlobalOnlyHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _GlobalOnlyHTTPConnection


class _GlobalOnlyHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _GlobalOnlyHTTPSConnection


class _GlobalOnlyAdapter(HTTPAdapter):
    """Transport adapter for requests that only connects to global addresses.

    When a proxy is configured, for example with the HTTPS_PROXY environment
    variable, requests uses a different pool manager, and we do not check
    anything: the connection then goes to the proxy, which may well be on a
    private address.  Filtering is the job of the proxy then.
    """

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _GlobalOnlyHTTPConnectionPool,
            "https": _GlobalOnlyHTTPSConnectionPool,
        }


def _download_feed_and_response(url, limit=MAXIMUM_RSS_FEED_SIZE_BYTES, headers=None):
    """Download an RSS feed from a url.

    The url is trusted: you should have already validated this with the
    _rss_feed_url_validator function.

    We add a timeout and limit the maximum data we read, to avoid requesting
    a 2 GB file.

    This function may raise exceptions from the requests library, or raise its
    own ValueErrors.  The caller should catch and handle this, if wanted.

    The function returns the contents of the feed, and the full response.
    Then the caller can still do something based on the response.
    """
    if limit <= 0:
        raise ValueError("You must pass a limit for the number of bytes.")
    # Follow redirects ourselves, so we can check each new url with the
    # url validator, and limit their number.
    # A connect and read timeout of slightly more than 3 seconds is recommended.
    # See https://docs.python-requests.org/en/latest/user/advanced/#timeouts
    # Only connect to global IP addresses.  The url validator only checks
    # the host name, which may still resolve to an internal address.
    with requests.Session() as session:
        adapter = _GlobalOnlyAdapter(max_retries=0)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        for _redirects in range(MAXIMUM_RSS_FEED_REDIRECTS + 1):
            response = session.get(
                url, stream=True, allow_redirects=False, timeout=3.5, headers=headers
            )
            if not response.is_redirect:
                return _read_response(response, limit)
            location = urljoin(response.url, response.headers["Location"])
            response.close()
            if not _is_valid_feed_url(location):
                raise ValueError(f"Feed {url} redirects to refused url {location}")
            logger.info(
                "Feed %s redirects to %s.  Consider using the new url.", url, location
            )
            url = location
        raise ValueError(f"Too many redirects for feed {url}")


def _read_response(response, limit):
    """Read the content of a streaming response, with a size limit."""
    response.raise_for_status()
    if response.status_code == 304:
        # not modified
        return b"", response

    # Check the content length header, if it exists.
    length = response.headers.get("Content-Length")
    if length and int(length) > limit:
        raise ValueError("Content-Length header too large")

    # Read the content in pieces, and stop as soon as we get more than the
    # limit: we don't want to load a multi Gigabyte file.  A piece may be
    # smaller than the requested size, for example one piece per chunk with
    # chunked transfer encoding, so we must count the total.
    content = bytearray()
    for chunk in response.iter_content(_READ_CHUNK_SIZE):
        content += chunk
        if len(content) > limit:
            response.close()
            raise ValueError("Downloaded too much content.")
    return bytes(content), response

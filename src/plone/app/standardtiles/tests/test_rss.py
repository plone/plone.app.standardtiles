from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from plone.app.standardtiles import _rss_helpers
from plone.app.standardtiles import rss
from plone.app.standardtiles.testing import PASTANDARDTILES_INTEGRATION_TESTING
from plone.app.testing import logout
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.subrequest.interfaces import ISubRequest
from unittest import mock
from zope.interface import alsoProvides
from zope.interface import Invalid

import os
import plone.app.standardtiles.tests as test_dir
import requests
import socket
import threading
import time
import unittest

FEED_FILE = os.path.join(os.path.dirname(test_dir.__file__), "RSS.xml")

EVIL_FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Evil feed</title>
    <link>javascript:alert('site')</link>
    <item>
      <title>Evil item</title>
      <link>javascript:alert('item')</link>
    </item>
    <item>
      <title>Good item</title>
      <link>https://example.org/good</link>
    </item>
  </channel>
</rss>
"""


def mock_download(data, status_code=200):
    response = mock.Mock(status_code=status_code, headers={})
    return mock.patch.object(
        rss, "_download_feed_and_response", return_value=(data, response)
    )


class TestValidators(unittest.TestCase):
    def test_rss_feed_url_validator_good(self):
        validator = _rss_helpers._rss_feed_url_validator
        self.assertTrue(validator(""))
        self.assertTrue(validator("https://plone.org/RSS"))
        self.assertTrue(validator("http://example.org/feed.xml"))

    def test_rss_feed_url_validator_bad(self):
        validator = _rss_helpers._rss_feed_url_validator
        for url in (
            "file:///etc/passwd",
            "FILE:///etc/passwd",
            FEED_FILE,
            "javascript:alert(1)",
            "ftp://example.org/feed",
            "//example.org/feed",
            "https:example.org",
            " https://example.org",
            "https://example.org\nhttps://example.com",
            "http://localhost/feed",
            "http://backend/feed",
            "http://example.org:8080/feed",
            "http://127.0.0.1/feed",
            "http://169.254.169.254/latest/meta-data/",
            "http://host.docker.internal/feed",
            "<rss><channel><title>Hi</title></channel></rss>",
        ):
            with self.assertRaises(Invalid, msg=url):
                validator(url)

    def test_schema_minimum_timeout(self):
        from zope.schema.interfaces import TooSmall

        field = rss.IRSSTile["timeout"]
        field.validate(rss.MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES)
        with self.assertRaises(TooSmall):
            field.validate(rss.MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES - 1)

    def test_schema_uses_validator(self):
        field = rss.IRSSTile["url"]
        field.validate("https://plone.org/RSS")
        with self.assertRaises(Invalid):
            field.validate("file:///etc/passwd")


class TestRSSFeed(unittest.TestCase):
    def test_file_url(self):
        with mock_download(b"") as download:
            feed = rss.RSSFeed("file://" + FEED_FILE, 1)
            self.assertFalse(feed.update())
        download.assert_not_called()
        self.assertTrue(feed.loaded)
        self.assertTrue(feed.update_failed)
        self.assertFalse(feed.ok)
        self.assertEqual(feed.items, [])

    def test_string_feed(self):
        with open(FEED_FILE) as myfile:
            data = myfile.read()
        with mock_download(b"") as download:
            feed = rss.RSSFeed(data, 1)
            self.assertFalse(feed.update())
        download.assert_not_called()
        self.assertFalse(feed.ok)
        self.assertEqual(feed.items, [])

    def test_feed(self):
        with open(FEED_FILE, "rb") as myfile:
            data = myfile.read()
        with mock_download(data) as download:
            feed = rss.RSSFeed("https://example.org/RSS", 1)
            self.assertTrue(feed.update())
        download.assert_called_once()
        self.assertTrue(feed.ok)
        self.assertEqual(feed.siteurl, "http://localhost:55440/plone")
        self.assertEqual(feed.items[0]["url"], "http://localhost:55440/plone/doc-one")

    def test_javascript_links(self):
        with mock_download(EVIL_FEED):
            feed = rss.RSSFeed("https://example.org/RSS", 1)
            self.assertTrue(feed.update())
        self.assertEqual(feed.title, "Evil feed")
        self.assertEqual(feed.siteurl, "")
        self.assertEqual(
            [item["url"] for item in feed.items], ["#", "https://example.org/good"]
        )

    def test_download_error(self):
        with mock.patch.object(
            rss, "_download_feed_and_response", side_effect=ValueError("too large")
        ):
            feed = rss.RSSFeed("https://example.org/RSS", 1)
            self.assertFalse(feed.update())
        self.assertTrue(feed.update_failed)
        self.assertFalse(feed.ok)

    def test_needs_update(self):
        feed = rss.RSSFeed("https://example.org/RSS", 10)
        self.assertTrue(feed.needs_update)
        feed._last_update_time_in_minutes = time.time() / 60
        self.assertFalse(feed.needs_update)
        feed._last_update_time_in_minutes = time.time() / 60 - 11
        self.assertTrue(feed.needs_update)


class TestRSSTile(unittest.TestCase):
    layer = PASTANDARDTILES_INTEGRATION_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        self.request = self.layer["request"]
        # An editor may let the tile download a feed.
        setRoles(self.portal, TEST_USER_ID, ["Editor"])
        rss.FEED_DATA.clear()

    def tearDown(self):
        rss.FEED_DATA.clear()

    def get_tile(self, **data):
        tile = rss.RSSTile(self.portal, self.request)
        tile.__name__ = "plone.app.standardtiles.rss"
        tile.id = "unique"
        tile.data.update(data)
        return tile

    def test_anonymous(self):
        logout()
        with mock_download(EVIL_FEED) as download:
            tile = self.get_tile(url="https://example.org/RSS", count=5, timeout=100)
            tile.update()
            self.assertFalse(tile.enabled)
            self.assertEqual(tile.items, [])
        download.assert_not_called()
        self.assertEqual(rss.FEED_DATA, {})

    def test_member(self):
        """A Member who cannot edit the context cannot make us download."""
        setRoles(self.portal, TEST_USER_ID, ["Member"])
        with mock_download(EVIL_FEED) as download:
            tile = self.get_tile(url="https://example.org/RSS", count=5, timeout=100)
            tile.update()
            self.assertFalse(tile.enabled)
        download.assert_not_called()
        self.assertEqual(rss.FEED_DATA, {})

    def test_anonymous_subrequest(self):
        """A layout is rendered with subrequests: anonymous can see the feed."""
        logout()
        alsoProvides(self.request, ISubRequest)
        with mock_download(EVIL_FEED) as download:
            tile = self.get_tile(url="https://example.org/RSS", count=5, timeout=100)
            tile.update()
            self.assertTrue(tile.enabled)
            self.assertEqual(tile.title, "Evil feed")
        download.assert_called_once()

    def test_anonymous_real_subrequest(self):
        """Render the tile like plone.app.blocks does: with a subrequest."""
        from plone.subrequest import subrequest
        from urllib.parse import quote

        logout()
        url = (
            "/".join(self.portal.getPhysicalPath())
            + "/@@plone.app.standardtiles.rss/unique?url="
            + quote("https://example.org/RSS")
        )
        with mock_download(EVIL_FEED) as download:
            response = subrequest(url)
        download.assert_called_once()
        self.assertEqual(response.status, 200)
        self.assertIn("Evil feed", response.getBody().decode())

    def test_invalid_url_is_not_stored(self):
        with mock_download(b"") as download:
            for url in (
                "file://" + FEED_FILE,
                "http://127.0.0.1/",
                "http://localhost:8080/",
            ):
                tile = self.get_tile(url=url, count=5, timeout=100)
                tile.update()
                self.assertFalse(tile.enabled)
        download.assert_not_called()
        self.assertEqual(rss.FEED_DATA, {})

    def test_feed_data_is_limited(self):
        with mock_download(EVIL_FEED):
            for idx in range(rss.MAXIMUM_RSS_FEEDS + 10):
                url = f"https://example.org/feed{idx}"
                tile = self.get_tile(url=url, count=5, timeout=100)
                tile.update()
        self.assertEqual(len(rss.FEED_DATA), rss.MAXIMUM_RSS_FEEDS)
        # The last one is still there, the first one was removed.
        self.assertIn(url, rss.FEED_DATA)
        self.assertNotIn("https://example.org/feed0", rss.FEED_DATA)

    def test_minimum_timeout(self):
        tile = self.get_tile(url="https://example.org/RSS", timeout=1)
        self.assertEqual(
            tile._getFeed().timeout, rss.MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES
        )
        rss.FEED_DATA.clear()
        tile = self.get_tile(url="https://example.org/RSS", timeout=60)
        self.assertEqual(tile._getFeed().timeout, 60)

    def test_feed_is_cached(self):
        with mock_download(EVIL_FEED) as download:
            for _idx in range(3):
                tile = self.get_tile(url="https://example.org/RSS", timeout=-1)
                tile.update()
        download.assert_called_once()

    def test_render_javascript_links(self):
        self.request.form.update(
            {"url": "https://example.org/RSS", "count": "5", "timeout": "100"}
        )
        tile = self.portal.restrictedTraverse("@@plone.app.standardtiles.rss/unique")
        with mock_download(EVIL_FEED):
            result = tile()
        self.assertIn("Evil item", result)
        self.assertIn("https://example.org/good", result)
        self.assertNotIn("javascript", result)


class FeedHandler(BaseHTTPRequestHandler):
    """Serve the evil feed, or what the routes of the server say.

    A route is a function that gets the handler.
    """

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.hosts.append(self.headers["Host"])
        self.server.paths.append(self.path)
        route = self.server.routes.get(self.path)
        if route is not None:
            route(self)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml")
        self.send_header("Content-Length", str(len(EVIL_FEED)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(EVIL_FEED)

    def send_chunked(self, data, chunk_size):
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        for start in range(0, len(data), chunk_size):
            chunk = data[start : start + chunk_size]
            try:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            except OSError:
                # The client stopped reading.
                return
            self.server.sent += len(chunk)
        self.wfile.write(b"0\r\n\r\n")

    def send_redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, *args):
        pass


@contextmanager
def local_server():
    """Run an http server on 127.0.0.1, on a free port."""
    server = HTTPServer(("127.0.0.1", 0), FeedHandler)
    server.hosts = []
    server.paths = []
    server.routes = {}
    server.sent = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def fake_dns(mapping):
    """Let some host names resolve to the given IP addresses."""
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host in mapping:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in mapping[host]
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    with mock.patch.object(socket, "getaddrinfo", getaddrinfo):
        yield


class TestAddressCheck(unittest.TestCase):
    def test_is_allowed_address(self):
        check = _rss_helpers._is_allowed_address
        for address in (
            "8.8.8.8",
            "151.101.1.69",
            "2a04:4e42::645",
        ):
            self.assertTrue(check(address), address)
        for address in (
            "127.0.0.1",
            "127.1.2.3",
            "0.0.0.0",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "224.0.0.1",
            "255.255.255.255",
            "::1",
            "::",
            "fe80::1",
            "fe80::1%eth0",
            "fc00::1",
            "fd00:ec2::254",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "not an address",
        ):
            self.assertFalse(check(address), address)

    def test_refuse_host_with_internal_address(self):
        """A host name may resolve to an internal address: refuse it."""
        with local_server() as server:
            port = server.server_address[1]
            url = f"http://feed.example.org:{port}/feed"
            with fake_dns({"feed.example.org": ["127.0.0.1"]}):
                with self.assertRaises(requests.exceptions.ConnectionError) as cm:
                    _rss_helpers._download_feed_and_response(url)
            self.assertIn("non-public", str(cm.exception))
            self.assertEqual(server.hosts, [])

    def test_refuse_host_with_one_internal_address(self):
        with local_server() as server:
            port = server.server_address[1]
            url = f"http://feed.example.org:{port}/feed"
            with fake_dns({"feed.example.org": ["8.8.8.8", "127.0.0.1"]}):
                with self.assertRaises(requests.exceptions.ConnectionError):
                    _rss_helpers._download_feed_and_response(url)
            self.assertEqual(server.hosts, [])

    def test_connect_to_checked_address(self):
        """We connect to the address that we checked, with the original host."""
        with local_server() as server:
            port = server.server_address[1]
            url = f"http://feed.example.org:{port}/feed"
            with fake_dns({"feed.example.org": ["127.0.0.1"]}):
                with mock.patch.object(
                    _rss_helpers, "_is_allowed_address", return_value=True
                ):
                    contents, response = _rss_helpers._download_feed_and_response(url)
            self.assertEqual(contents, EVIL_FEED)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(server.hosts, [f"feed.example.org:{port}"])

    def test_feed_with_internal_address(self):
        with local_server() as server:
            with fake_dns({"feed.example.org": ["127.0.0.1"]}):
                feed = rss.RSSFeed("http://feed.example.org/feed", 10)
                self.assertFalse(feed.update())
            self.assertEqual(server.hosts, [])
        self.assertTrue(feed.update_failed)
        self.assertFalse(feed.ok)


class TestDownload(unittest.TestCase):
    """Test downloading from a local server.

    The address check refuses 127.0.0.1, so we switch it off.  We call the
    download function directly, because the url validator refuses ports.
    """

    def setUp(self):
        patcher = mock.patch.object(
            _rss_helpers, "_is_allowed_address", return_value=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_chunked(self):
        """Read all chunks, not only the last one."""
        data = EVIL_FEED * 30
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/feed"] = lambda handler: handler.send_chunked(data, 1024)
            contents, response = _rss_helpers._download_feed_and_response(
                f"http://127.0.0.1:{port}/feed"
            )
        self.assertEqual(contents, data)
        self.assertEqual(response.status_code, 200)

    def test_chunked_too_large(self):
        """The size limit holds for chunked responses."""
        chunk_size = 1024
        data = b"x" * chunk_size * 4000

        def send(handler):
            # Use a small send buffer.  Otherwise the server may write all
            # data into the socket buffers before the client has even started
            # reading.  On Linux these buffers can grow to several megabytes.
            handler.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * chunk_size
            )
            handler.send_chunked(data, chunk_size)

        with local_server() as server:
            port = server.server_address[1]
            server.routes["/feed"] = send
            with self.assertRaises(ValueError):
                _rss_helpers._download_feed_and_response(
                    f"http://127.0.0.1:{port}/feed", limit=10 * chunk_size
                )
        # We may read a bit more than the limit, and the server may send a
        # bit more than we read, but certainly not everything.
        self.assertLess(server.sent, len(data) / 2)

    def test_redirect_to_refused_url(self):
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/feed"] = lambda handler: handler.send_redirect(
                "http://localhost/feed"
            )
            with self.assertRaises(ValueError):
                _rss_helpers._download_feed_and_response(
                    f"http://127.0.0.1:{port}/feed"
                )
        self.assertEqual(server.paths, ["/feed"])

    def test_redirect(self):
        """Follow a redirect to a url that the validator accepts."""
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/old"] = lambda handler: handler.send_redirect("/feed")
            with mock.patch.object(
                _rss_helpers, "_is_valid_feed_url", return_value=True
            ) as validator:
                contents, response = _rss_helpers._download_feed_and_response(
                    f"http://127.0.0.1:{port}/old"
                )
        self.assertEqual(contents, EVIL_FEED)
        self.assertEqual(server.paths, ["/old", "/feed"])
        # The relative location is checked as a full url.
        validator.assert_called_once_with(f"http://127.0.0.1:{port}/feed")

    def test_too_many_redirects(self):
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/feed"] = lambda handler: handler.send_redirect("/feed")
            with mock.patch.object(
                _rss_helpers, "_is_valid_feed_url", return_value=True
            ):
                with self.assertRaises(ValueError):
                    _rss_helpers._download_feed_and_response(
                        f"http://127.0.0.1:{port}/feed"
                    )
        self.assertEqual(len(server.paths), _rss_helpers.MAXIMUM_RSS_FEED_REDIRECTS + 1)

    def test_redirect_to_internal_address(self):
        """The address check also applies after a redirect."""
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/feed"] = lambda handler: handler.send_redirect(
                f"http://internal.example.org:{port}/internal"
            )
            with fake_dns(
                {
                    "feed.example.org": ["127.0.0.1"],
                    "internal.example.org": ["127.0.0.1"],
                }
            ):
                with mock.patch.object(
                    _rss_helpers, "_is_valid_feed_url", return_value=True
                ):
                    # Allow the first connection, refuse the second.
                    with mock.patch.object(
                        _rss_helpers, "_is_allowed_address", side_effect=[True, False]
                    ):
                        with self.assertRaises(requests.exceptions.ConnectionError):
                            _rss_helpers._download_feed_and_response(
                                f"http://feed.example.org:{port}/feed"
                            )
        self.assertEqual(server.paths, ["/feed"])

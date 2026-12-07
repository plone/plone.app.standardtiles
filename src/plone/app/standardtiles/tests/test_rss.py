from plone.app.standardtiles import _rss_helpers
from plone.app.standardtiles import rss
from plone.app.standardtiles.testing import PASTANDARDTILES_INTEGRATION_TESTING
from unittest import mock
from zope.interface import Invalid

import os
import plone.app.standardtiles.tests as test_dir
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
        rss.FEED_DATA.clear()

    def tearDown(self):
        rss.FEED_DATA.clear()

    def get_tile(self, **data):
        tile = rss.RSSTile(self.portal, self.request)
        tile.__name__ = "plone.app.standardtiles.rss"
        tile.id = "unique"
        tile.data.update(data)
        return tile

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

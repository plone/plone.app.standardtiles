from AccessControl import getSecurityManager
from DateTime import DateTime
from DateTime.interfaces import DateTimeError
from io import BytesIO
from logging import getLogger
from plone.app.standardtiles import PloneMessageFactory as _
from plone.app.standardtiles._rss_helpers import _download_feed_and_response
from plone.app.standardtiles._rss_helpers import _is_valid_feed_url
from plone.app.standardtiles._rss_helpers import _rss_feed_url_validator
from plone.app.standardtiles._rss_helpers import _safe_link
from plone.subrequest.interfaces import ISubRequest
from plone.supermodel.model import Schema
from plone.tiles.tile import Tile
from zope import schema
from zope.component import getMultiAdapter
from zope.interface import implementer
from zope.interface import Interface
from zope.interface import Invalid

import feedparser
import os
import time

# Accept these bozo_exceptions encountered by feedparser when parsing
# the feed:
ACCEPTED_FEEDPARSER_EXCEPTIONS = (feedparser.CharacterEncodingOverride,)


# store the feeds here (which means in RAM)
FEED_DATA = {}  # url: ({date, title, url, itemlist})

# Keep at most this many feeds in FEED_DATA.  The url comes from the tile
# data, which may come from the request, so we must not let this grow forever.
MAXIMUM_RSS_FEEDS = int(os.getenv("MAXIMUM_RSS_FEEDS", 100))

# Reload a feed at most once every this many minutes.  The timeout may come
# from the request, so we must not let a visitor make us download a feed on
# every request.
MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES = int(
    os.getenv("MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES", 5)
)

logger = getLogger(__name__)


class IRSSTile(Schema):
    """RSS tile schema interface."""

    portlet_title = schema.TextLine(
        title=_("Title"),
        description=_(
            "Title of the portlet. If omitted, the title of the " "feed will be used."
        ),
        required=False,
        default="",
    )

    count = schema.Int(
        title=_("Number of items to display"),
        description=_("How many items to list."),
        required=True,
        default=5,
    )

    url = schema.TextLine(
        title=_("URL of RSS feed"),
        description=_("Link of the RSS feed to display."),
        required=True,
        constraint=_rss_feed_url_validator,
        default="",
    )

    timeout = schema.Int(
        title=_("Feed reload timeout"),
        description=_("Time in minutes after which the feed should be " "reloaded."),
        required=True,
        min=MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES,
        default=100,
    )


class RSSTile(Tile):
    """The RSS tile displays a configured RSS feed."""

    def __call__(self):
        self.context_state = getMultiAdapter(
            (self.context, self.request), name="plone_context_state"
        )
        self.update()
        return self.index()

    def deferred_update(self):
        """refresh data for serving via KSS"""
        feed = self._getFeed()
        feed.update()

    def update(self):
        """update data before rendering. We can not wait for KSS since users
        may not be using KSS."""
        self.deferred_update()

    def _may_fetch(self):
        """May this request make us download the feed?

        The tile data, including the url, comes from the query string, so
        anyone can call the tile with any url.  Only trust it when:

        - This is a subrequest.  This is how plone.app.blocks renders the
          tiles of a (Mosaic) layout, which an editor has stored.
        - The user may edit the context.  This is the case when the tile is
          shown in the Mosaic editor.
        """
        if ISubRequest.providedBy(self.request):
            return True
        return bool(
            getSecurityManager().checkPermission("Modify portal content", self.context)
        )

    def _getFeed(self):
        """return a feed object but do not update it"""
        url = self.data.get("url") or ""
        # The timeout may come from the request, and may not have been
        # validated against the schema.
        timeout = max(
            self.data.get("timeout") or 100, MINIMUM_RSS_FEED_RELOAD_TIMEOUT_MINUTES
        )
        if not self._may_fetch():
            # Do not download anything, and do not store anything.
            # RSSFeed refuses to load an empty url.
            return RSSFeed("", timeout)
        if not _is_valid_feed_url(url):
            # The tile data may come from the request, so we cannot trust it.
            # Do not store this feed, otherwise FEED_DATA can be filled with
            # junk.  RSSFeed refuses to load it.
            return RSSFeed(url, timeout)
        feed = FEED_DATA.get(url, None)
        if feed is None:
            # Make room by removing the oldest feeds.
            while FEED_DATA and len(FEED_DATA) >= MAXIMUM_RSS_FEEDS:
                del FEED_DATA[next(iter(FEED_DATA))]
            # create it
            feed = FEED_DATA[url] = RSSFeed(url, timeout)
        return feed

    @property
    def feedurl(self):
        """return url of feed for portlet"""
        return self._getFeed().url

    @property
    def siteurl(self):
        """return url of site for portlet"""
        return self._getFeed().siteurl

    @property
    def feedlink(self):
        """return rss url of feed for portlet"""
        return self._getFeed().feed_link

    @property
    def title(self):
        """return title of feed for portlet"""
        return self.data.get("portlet_title", "") or self._getFeed().title

    @property
    def feedAvailable(self):
        """checks if the feed data is available"""
        return self._getFeed().ok

    @property
    def items(self):
        return self._getFeed().items[: self.data.get("count")]

    @property
    def enabled(self):
        return self._getFeed().ok


class IFeed(Interface):
    def __init__(url, timeout):
        """Initialize the feed with the given url. will not automatically load
        it timeout defines the time between updates in minutes.
        """

    def loaded():
        """Return if this feed is in a loaded state."""

    def title():
        """Return the title of the feed."""

    def items():
        """Return the items of the feed."""

    def feed_link():
        """Return the url of this feed in feed:// format."""

    def site_url():
        """Return the URL of the site."""

    def last_update_time_in_minutes():
        """Return the time this feed was last updated in minutes since epoch."""

    def last_update_time():
        """Return the time the feed was last updated as DateTime object."""

    def needs_update():
        """return if this feed needs to be updated."""

    def update():
        """Update this feed. will automatically check failure state etc.
        returns True or False whether it succeeded or not.
        """

    def update_failed():
        """Return if the last update failed or not."""

    def ok():
        """Is this feed ok to display?"""


@implementer(IFeed)
class RSSFeed:
    """An RSS feed."""

    # TODO: discuss whether we want an increasing update time here, probably
    # not though
    # time in minutes after which we retry to load it after a failure
    FAILURE_DELAY = 10

    def __init__(self, url, timeout):
        self.url = url
        self.timeout = timeout

        self._items = []
        self._title = ""
        self._siteurl = ""
        self._loaded = False  # is the feed loaded
        self._failed = False  # does it fail at the last update?
        self._last_update_time_in_minutes = 0  # when was the feed updated?
        self._last_update_time = None  # time as DateTime or Nonw
        self._etag = None
        self._modified = None

    @property
    def last_update_time_in_minutes(self):
        """Return the time the last update was done in minutes."""
        return self._last_update_time_in_minutes

    @property
    def last_update_time(self):
        """Return the time the last update was done in minutes."""
        return self._last_update_time

    @property
    def update_failed(self):
        return self._failed

    @property
    def ok(self):
        return not self._failed and self._loaded

    @property
    def loaded(self):
        """Return whether this feed is loaded or not."""
        return self._loaded

    @property
    def needs_update(self):
        """Check if this feed needs updating."""
        now = time.time() / 60
        return (self.last_update_time_in_minutes + self.timeout) < now

    def update(self):
        """Update this feed."""
        now = time.time() / 60  # time in minutes

        try:
            # check for failure and retry
            if self.update_failed:
                if (self.last_update_time_in_minutes + self.FAILURE_DELAY) < now:
                    return self._retrieveFeed()
                else:
                    return False

            # check for regular update
            if self.needs_update:
                return self._retrieveFeed()
        except Exception:
            self._loaded = True
            self._failed = True
            logger.exception("failed to update RSS feed %s", self.url)
            return False

        return self.ok

    def _buildItemDict(self, item):
        itemdict = {
            "title": item.title,
            "url": _safe_link(item.links[0]["href"]),
            "summary": item.get("description", ""),
        }
        for key in ("updated", "published"):
            if hasattr(item, key):
                try:
                    itemdict[key] = DateTime(getattr(item, key))
                except DateTimeError:
                    # It's okay to drop it because in the template,
                    # this is checked with ``exists:``
                    pass
        return itemdict

    def _retrieveFeed(self):
        """Do the actual work and try to retrieve the feed."""
        url = self.url
        if url:
            # Prevent loading local files, urls on the local network,
            # a feed passed as string, and other possible hacks.
            try:
                _rss_feed_url_validator(url)
            except Invalid:
                logger.warning("Refusing to load RSS url %r", url)
                url = ""
        if url != "":
            self._last_update_time_in_minutes = time.time() / 60
            self._last_update_time = DateTime()
            headers = {}
            if self._modified:
                headers["If-Modified-Since"] = self._modified
            if self._etag:
                headers["If-None-Match"] = self._etag
            # Do not pass the url to feedparser: it would happily read local
            # files, follow redirects, and download a feed of any size.
            # So we first download it ourselves, then pass the contents.
            contents, response = _download_feed_and_response(url, headers=headers)
            # If the response was 304, nothing changed!
            # So we don't even need to ask feedparser to parse the contents.
            if response.status_code != 304:
                # lowercase all of the HTTP headers for comparisons per
                # RFC 2616.  That is what feedparser does when it loads a url.
                response_headers = {k.lower(): v for k, v in response.headers.items()}
                d = feedparser.parse(
                    BytesIO(contents), response_headers=response_headers
                )
                if getattr(d, "bozo", 0) == 1 and not isinstance(
                    d.get("bozo_exception"), ACCEPTED_FEEDPARSER_EXCEPTIONS
                ):
                    self._loaded = True  # we tried at least but have a failed load
                    self._failed = True
                    logger.info(
                        "failed to update RSS feed %s", d.get("bozo_exception", None)
                    )
                    return False

                self._etag = response.headers.get("etag", None)
                self._modified = response.headers.get("last-modified", None)
                self._title = d.feed.get("title", "")
                self._siteurl = _safe_link(d.feed.get("link", ""))
                if self._siteurl == "#":
                    self._siteurl = ""

                self._items = []
                for item in d["items"]:
                    try:
                        itemdict = self._buildItemDict(item)
                    except (AttributeError, IndexError, KeyError):
                        continue
                    self._items.append(itemdict)
            self._loaded = True
            self._failed = False
            return True

        self._loaded = True
        self._failed = True  # no (valid) url set means failed
        return False

    @property
    def items(self):
        return self._items

    # convenience methods for displaying

    @property
    def feed_link(self):
        """Return rss url of feed for portlet."""
        return self.url.replace("http://", "feed://")

    @property
    def title(self):
        """Return title of feed for portlet."""
        return self._title

    @property
    def siteurl(self):
        """Return the link to the site the RSS feed points to."""
        return self._siteurl

"""Helper functions for the RSS tile.

Most of this is copied from plone.app.portlets.portlets.rss.
We will probably put a version of this in plone.base, and then we can import
it from there.
"""

from html import unescape
from logging import getLogger
from plone.app.standardtiles import PloneMessageFactory as _
from urllib.parse import urlsplit
from zope.interface import Invalid

import os
import requests

# Try downloading at most this amount of bytes:
MAXIMUM_RSS_FEED_SIZE_BYTES = int(os.getenv("MAXIMUM_RSS_FEED_SIZE_BYTES", 1000000))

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
    # Don't allow redirects.  Otherwise that could circumvent our url validator.
    # A connect and read timeout of slightly more than 3 seconds is recommended.
    # See https://docs.python-requests.org/en/latest/user/advanced/#timeouts
    response = requests.get(
        url, stream=True, allow_redirects=False, timeout=3.5, headers=headers
    )
    response.raise_for_status()
    chunk = b""
    if response.status_code == 304:
        # not modified
        return chunk, response

    # Check the content length header, if it exists.
    length = response.headers.get("Content-Length")
    if length and int(length) > limit:
        raise ValueError("Content-Length header too large")

    # Try to read at most until limit plus 1 bytes.  We may get less, which
    # is fine.  If we get more than the limit, then we refuse: we don't want
    # to load a multi Gigabyte file.  Note that internally this may very
    # well use multiple chunked requests.
    for chunk in response.iter_content(limit + 1):
        if len(chunk) > limit:
            raise ValueError("Downloaded too much content.")
    return chunk, response

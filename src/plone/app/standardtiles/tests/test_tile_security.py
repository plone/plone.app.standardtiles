"""Tiles take their data from the request: visitors must not abuse that."""

from plone.app.standardtiles.testing import PASTANDARDTILES_FIXTURE
from plone.app.standardtiles.testing import PASTANDARDTILES_INTEGRATION_TESTING
from plone.app.testing import applyProfile
from plone.app.testing import FunctionalTesting
from plone.app.testing import logout
from plone.app.testing import PloneSandboxLayer
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.registry.interfaces import IRegistry
from plone.subrequest import subrequest
from plone.uuid.interfaces import IUUID
from urllib.parse import urlencode
from zope.annotation.interfaces import IAnnotations
from zope.component import getUtility

import transaction
import unittest

try:
    import plone.restapi
except ImportError:
    plone.restapi = None

SCRIPT = "<script>alert('evil')</script>"


class RestAPILayer(PloneSandboxLayer):
    defaultBases = (PASTANDARDTILES_FIXTURE,)

    def setUpZope(self, app, configurationContext):
        self.loadZCML(package=plone.restapi)

    def setUpPloneSite(self, portal):
        applyProfile(portal, "plone.restapi:default")


if plone.restapi is not None:
    RESTAPI_FUNCTIONAL_TESTING = FunctionalTesting(
        bases=(RestAPILayer(),), name="PAStandardTiles:RestAPI:Functional"
    )
else:
    RESTAPI_FUNCTIONAL_TESTING = None


class TestTileSecurity(unittest.TestCase):
    layer = PASTANDARDTILES_INTEGRATION_TESTING

    def setUp(self):
        self.portal = self.layer["portal"]
        self.request = self.layer["request"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        self.portal.invokeFactory("Document", "page", title="A page")
        self.page = self.portal["page"]
        self.page_uid = IUUID(self.page)

    def tile(self, name, method="GET", **form):
        self.request.environ["REQUEST_METHOD"] = method
        self.request.form.update(form)
        return self.portal.restrictedTraverse(f"@@{name}/unique")

    def portal_path(self):
        return "/".join(self.portal.getPhysicalPath())

    # Existing content tile

    def test_existing_content_view_not_in_vocabulary(self):
        tile = self.tile(
            "plone.app.standardtiles.existingcontent",
            content_uid=self.page_uid,
            view_template="edit",
        )
        self.assertEqual(tile.content_view_name, "")
        self.assertIsNone(tile.content_view)

    def test_existing_content_view_permission(self):
        registry = getUtility(IRegistry)
        registry["plone.app.standardtiles.content_views"] = {"edit": "Edit form"}
        tile = self.tile(
            "plone.app.standardtiles.existingcontent",
            content_uid=self.page_uid,
            view_template="edit",
        )
        # Managers may use the edit form.
        self.assertIsNotNone(tile.content_view)
        # Anonymous may not.
        logout()
        # content_view is memoized on the request.
        IAnnotations(self.request).pop("plone.memoize", None)
        tile = self.tile(
            "plone.app.standardtiles.existingcontent",
            content_uid=self.page_uid,
            view_template="edit",
        )
        self.assertEqual(tile.content_view_name, "edit")
        self.assertIsNone(tile.content_view)

    def test_existing_content_default_layout(self):
        logout()
        tile = self.tile(
            "plone.app.standardtiles.existingcontent",
            content_uid=self.page_uid,
            view_template="default_layout",
        )
        self.assertEqual(tile.content_view_name, self.page.getLayout())
        self.assertIsNotNone(tile.content_view)

    # Content listing tile

    def test_content_listing_view_not_in_vocabulary(self):
        """An unknown view name falls back to the listing view."""
        logout()
        tile = self.tile(
            "plone.app.standardtiles.contentlisting",
            view_template="no_such_view",
        )
        tile.update()
        # Before, this gave a ComponentLookupError.
        self.assertTrue(tile.contents())

    # Raw embed tile

    def test_rawembed_get(self):
        tile = self.tile(
            "plone.app.standardtiles.rawembed",
            tile_title="Hello",
            html_snippet=SCRIPT,
        )
        self.assertFalse(tile.html_snippet)

    def test_rawembed_post(self):
        """A form on another site can make an editor POST this."""
        tile = self.tile(
            "plone.app.standardtiles.rawembed",
            method="POST",
            tile_title="Hello",
            html_snippet=SCRIPT,
        )
        self.assertEqual(tile.html_snippet, "")
        self.assertNotIn(SCRIPT, tile())

    def test_rawembed_subrequest(self):
        """A layout is rendered with subrequests, which are trusted."""
        url = (
            self.portal_path()
            + "/@@plone.app.standardtiles.rawembed/unique?"
            + urlencode({"tile_title": "Hello", "html_snippet": SCRIPT})
        )
        response = subrequest(url)
        self.assertEqual(response.status, 200)
        self.assertIn(SCRIPT, response.getBody().decode())

    # HTML tile

    def test_html_post_layouteditor(self):
        """With _layouteditor the safe html transform is skipped."""
        tile = self.tile(
            "plone.app.standardtiles.html",
            method="POST",
            content=SCRIPT,
            _layouteditor="true",
        )
        self.assertNotIn("script", tile())

    def test_html_subrequest(self):
        url = (
            self.portal_path()
            + "/@@plone.app.standardtiles.html/unique?"
            + urlencode({"content": "<p>Hello</p>" + SCRIPT})
        )
        response = subrequest(url)
        body = response.getBody().decode()
        self.assertIn("<p>Hello</p>", body)
        # The safe html transform removes the script.
        self.assertNotIn("script", body)


@unittest.skipIf(plone.restapi is None, "plone.restapi is not installed")
class TestRestService(unittest.TestCase):
    layer = RESTAPI_FUNCTIONAL_TESTING

    def patch_title(self):
        """Try to change the title of a folder as anonymous, with the tile."""
        from plone.testing.zope import Browser

        portal = self.layer["portal"]
        setRoles(portal, TEST_USER_ID, ["Manager"])
        portal.invokeFactory("Folder", "folder", title="Original")
        folder_uid = IUUID(portal["folder"])
        transaction.commit()
        browser = Browser(self.layer["app"])
        browser.handleErrors = True
        browser.raiseHttpErrors = False
        browser.addHeader("Prefer", "return=representation")
        browser.post(
            portal.absolute_url()
            + "/@@plone.app.standardtiles.existingcontent?"
            + urlencode(
                {"content_uid": folder_uid, "view_template": "PATCH_application_json_"}
            ),
            '{"title": "Changed"}',
            content_type="application/json",
        )
        transaction.begin()
        return portal["folder"].Title()

    def test_existing_content_rest_service(self):
        """Anonymous must not be able to run a REST service with this tile.

        This was reported: it changed the title of a published folder.
        """
        self.assertEqual(self.patch_title(), "Original")

    def test_existing_content_rest_service_in_vocabulary(self):
        """Even when an admin adds the service to the available views."""
        registry = getUtility(IRegistry)
        registry["plone.app.standardtiles.content_views"] = {
            "PATCH_application_json_": "Oops"
        }
        transaction.commit()
        self.assertEqual(self.patch_title(), "Original")

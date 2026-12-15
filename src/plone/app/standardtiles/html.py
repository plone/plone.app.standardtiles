from plone.app.standardtiles import _PMF as _
from plone.app.standardtiles.utils import is_untrusted_post
from plone.base.utils import safe_text
from plone.subrequest import ISubRequest
from plone.supermodel.directives import primary
from plone.supermodel.model import Schema
from plone.tiles import Tile
from plone.tiles.directives import ignore_querystring
from Products.CMFCore.utils import getToolByName
from zope import schema


class IHTMLTile(Schema):
    ignore_querystring("content")
    primary("content")
    content = schema.Text(
        title=_("HTML"),
        required=True,
    )


class HTMLTile(Tile):
    """
    A persistent HTML content tile that can be used for
    reusable layouts in the mosaic editor
    """

    def __call__(self):
        if is_untrusted_post(self.request):
            # This may come from the request.  See is_untrusted_post.
            content = None
        else:
            content = self.data.get("content")
        if content:
            # only transform is not rendering for layout editor
            if not self.request.get("_layouteditor") or ISubRequest.providedBy(
                self.request
            ):
                transforms = getToolByName(self.context, "portal_transforms")
                data = transforms.convertTo(
                    "text/x-html-safe",
                    safe_text(content),
                    mimetype="text/html",
                    context=self.context,
                )
                content = data.getData()
        else:
            content = "<p></p>"
        return f"<html><body>{safe_text(content)}</body></html>"

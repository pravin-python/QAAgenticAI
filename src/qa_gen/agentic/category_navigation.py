"""Read the site menu from the live HTML (a hint for the designer; no cases are written from it)."""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit



class MenuParser(HTMLParser):
    """Read the desktop Magento menu. Ignore account, mobile duplicate and footer links."""

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.links = []
        self.in_nav = False
        self.anchor = None
        self.parent = None

    def handle_starttag(self, tag, attrs):
        if tag == "nav":
            self.in_nav = True
            self.parent = None
        if tag == "a" and self.in_nav:
            self.anchor = dict(attrs)
            self.parts = []

    def handle_data(self, data):
        if self.anchor is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_nav = False
            self.anchor = None
        if tag != "a" or self.anchor is None:
            return
        anchor, self.anchor = self.anchor, None
        top = "level-0" in (anchor.get("class") or "").split()
        if top:
            self.parent = None
        elif not self.parent:
            return
        label = " ".join("".join(self.parts).split())
        dest = urlsplit(urljoin(self.url, anchor.get("href") or ""))
        origin = urlsplit(self.url)
        if ((dest.scheme, dest.netloc) != (origin.scheme, origin.netloc)
                or dest.query or dest.fragment or not re.fullmatch(r"/[\w/-]+\.html", dest.path)
                or not re.fullmatch(r"[\w &'-]{1,64}", label)):
            return
        if not top and not dest.path.startswith(self.parent["path"][:-5] + "/"):
            return
        row = dict(label=label, path=dest.path, parent="" if top else self.parent["label"])
        if top:
            self.parent = row
        if row not in self.links:
            self.links.append(row)

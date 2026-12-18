"""HTML page; a ``<noframes>`` element hides another format's bytes.

The element is from the time of frames. Browsers do not look into it, until it is
closed, and at the end of the file it need not be. If nobody else needs a place
near the start, the page stays there as it is::

    page | <noframes>: foreign bytes

Otherwise a short start comes first. If there is not even room for a long doctype,
it has one that means the same. Programs ignore the second doctype, and take the
attributes of the second ``<html>``::

    <!DOCTYPE html><meta charset=utf-8><noframes>: ... </noframes> | page | <noframes>: ...

A comment would be no good, because ``-->`` is in any 16 MB of random data once. The content
of ``<style>`` and ``<script>`` slows browsers down: 400 MB take minutes.
"""

import os
import re
import sys
from typing import List, Optional

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

OPEN, CLOSE = b"<noframes>", b"</noframes>"
#: A page may make everything in it visible.
OPEN_BEHIND = b"<noframes style=display:none!important>"
CLOSING = re.compile(rb"</noframes[\s/>]", re.IGNORECASE)
BOM = b"\xef\xbb\xbf"
#: Browsers look for the encoding in as many bytes.
PRESCAN = 1024
CHARSET = re.compile(rb"<meta\s[^>]*charset\s*=\s*[\"']?\s*([\w:.-]+)", re.IGNORECASE)
BEFORE_DOCTYPE = re.compile(rb"(?:\s|<!--.*?-->|<\?.*?>)*", re.DOTALL)
DOCTYPE = re.compile(rb"<!doctype\b[^>]*>", re.IGNORECASE)
#: With these, browsers behave like very old ones, as they do without any.
OLD_DOCTYPE = re.compile(rb"DTD HTML (?:[23]|4\.0 |4\.01 (?:Transitional|Frameset)//EN\"\s*>)", re.IGNORECASE)
STEP = 2 ** 24


class HTML(Format):
    """HTML page; wraps another format's foreign bytes in an element that browsers skip."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source HTML page.")

    def chunks(self) -> List[Chunk]:
        self.page = map_file(self.opts.file)
        if self.page[:2] in (b"\xff\xfe", b"\xfe\xff"):
            raise Exception(f"{self.opts.file} is in UTF-16; convert it to UTF-8 first")
        start = bytes(self.page[:65536])
        if not re.search(rb"<[a-z!]", start, re.IGNORECASE) or b"\0" in start:
            raise Exception(f"{self.opts.file} is not an HTML page")
        if start.startswith(BOM):
            self.page = self.page[len(BOM):]

        head = start[len(BOM):] if start.startswith(BOM) else start
        doctype, charset = self._doctype(head), self._charset(start)
        encoding = b"<meta charset=%s>" % charset if charset else b""
        self.start = doctype + encoding
        # Others only differ in the height of images in tables, at most.
        self.short_start = (b"" if not doctype or OLD_DOCTYPE.search(doctype) else b"<!DOCTYPE html>") + encoding
        self.needs_start = bool(charset) and not CHARSET.search(head[:PRESCAN])
        self.reserved = Chunk(self.short_start + OPEN, at=0)
        return [self.reserved]

    def claim(self, layout: Layout) -> List[Chunk]:
        layout.release(self.reserved)
        gaps = self.deps.envelope.free_ranges(self, layout, 0)
        start = self.start if self.needs_start else b""
        size = len(start) + len(self.page)
        if size + len(OPEN_BEHIND) <= gaps[0][1]:
            self.behind = Chunk(OPEN_BEHIND, at=size)
            self.close: Optional[Chunk] = None
            return [Chunk(start, at=0), Chunk(self.page, at=len(start)), self.behind]

        size = len(CLOSE) + len(self.page)
        at = next(begin for begin, end in gaps[1:] if begin + size + len(OPEN_BEHIND) <= end)
        self.close = Chunk(CLOSE, at=at)
        self.behind = Chunk(OPEN_BEHIND, at=at + size)
        if len(self.start + OPEN) > gaps[0][1]:
            self.start = self.short_start
        self.reserved = Chunk(self.start + OPEN, at=0)
        return [self.reserved, self.close, Chunk(self.page, at=at + len(CLOSE)), self.behind]

    def written(self, path: str) -> None:
        """Nothing can prevent that other formats contain the end of the element, but it is unlikely."""
        if not os.path.isfile(path):
            return  # a pipe
        data = map_file(path)
        ranges = [(self.behind.end, len(data))]
        if self.close:
            ranges.insert(0, (self.reserved.end, self.close.start))
        for begin, end in ranges:
            for pos in range(begin, end, STEP):
                found = CLOSING.search(data[pos:min(pos + STEP + len(CLOSE), end)])
                if found:
                    print(f"Warning: the other formats contain {CLOSE.decode()} at byte {pos + found.start()}, so "
                          "browsers will show what follows as text.", file=sys.stderr)
                    return

    # -- reading ------------------------------------------------------------

    @staticmethod
    def _doctype(page: bytes) -> bytes:
        found = DOCTYPE.match(page, BEFORE_DOCTYPE.match(page).end())
        return found[0] if found else b""

    def _charset(self, start: bytes) -> bytes:
        """The encoding, or nothing if it does not matter. Without a declaration,
        browsers guess, and the other formats would confuse them."""
        if start.startswith(BOM):
            return b"utf-8"
        found = CHARSET.search(start[:PRESCAN])
        if found:
            return found[1]
        page = bytes(self.page)
        if page.isascii():
            return b""
        try:
            page.decode("utf-8")
            return b"utf-8"
        except UnicodeDecodeError:
            print(f"Warning: {self.opts.file} does not say which encoding it has; the output says windows-1252.",
                  file=sys.stderr)
            return b"windows-1252"

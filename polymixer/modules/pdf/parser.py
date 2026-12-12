"""Minimal, dependency-free PDF reader used by the pdf module.

It does not interpret page content. It only does what is needed to relocate a
PDF's objects:

* tokenise and parse PDF objects (dicts, arrays, names, strings, numbers, refs);
* read the cross-reference data, whether it is a classic ``xref`` table, a
  cross-reference stream (PDF 1.5+, incl. PNG predictors) or a hybrid file,
  following the ``/Prev`` chain of incremental updates;
* locate every live indirect object and cut out its exact bytes, using the
  stream ``/Length`` (direct or indirect) instead of searching for keywords.

Objects stored inside object streams (``/Type /ObjStm``) are not cut out:
their xref entries refer to the object stream and an index, not to a byte
offset, so they stay valid when the object stream itself is moved.

Offsets in the xref are interpreted relative to the ``%PDF-`` header, which is
how qpdf and MuPDF treat files whose header is not at byte 0.
"""

import re
import zlib
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

WHITESPACE = frozenset(b"\x00\t\n\x0c\r ")
DELIMITERS = frozenset(b"()<>[]{}/%")
NUMBER = re.compile(rb"[+-]?(\d+\.?\d*|\.\d+)$")
HEADER = re.compile(rb"%PDF-(\d\.\d)")


class PDFError(Exception):
    """The input is not a PDF this reader can relocate."""


class Name(str):
    """A PDF name (``/Type``), stored without the leading slash."""


class Keyword(str):
    """A bare keyword or delimiter token (``obj``, ``R``, ``<<``, ...)."""


class PDFString(bytes):
    """A PDF string (literal or hex), stored decoded."""


@dataclass(frozen=True)
class Ref:
    num: int
    gen: int


# --------------------------------------------------------------------------
# Lexing and parsing
# --------------------------------------------------------------------------

def skip_ws(data: bytes, pos: int) -> int:
    """Skip whitespace and comments."""
    end = len(data)
    while pos < end:
        char = data[pos]
        if char in WHITESPACE:
            pos += 1
        elif char == 0x25:  # '%' comment up to end of line
            while pos < end and data[pos] not in (0x0A, 0x0D):
                pos += 1
        else:
            break
    return pos


def _read_literal(data: bytes, pos: int) -> Tuple[PDFString, int]:
    escapes = {ord("n"): 0x0A, ord("r"): 0x0D, ord("t"): 0x09, ord("b"): 0x08, ord("f"): 0x0C}
    out = bytearray()
    depth = 1
    pos += 1
    end = len(data)
    while pos < end:
        char = data[pos]
        if char == 0x5C:  # backslash
            pos += 1
            if pos >= end:
                break
            char = data[pos]
            if char in escapes:
                out.append(escapes[char])
            elif 0x30 <= char <= 0x37:  # octal, up to three digits
                digits = 1
                while digits < 3 and pos + 1 < end and 0x30 <= data[pos + 1] <= 0x37:
                    pos += 1
                    digits += 1
                out.append(int(data[pos - digits + 1:pos + 1], 8) & 0xFF)
            elif char == 0x0D:  # line continuation
                if pos + 1 < end and data[pos + 1] == 0x0A:
                    pos += 1
            elif char == 0x0A:
                pass
            else:
                out.append(char)
        elif char == 0x28:  # '('
            depth += 1
            out.append(char)
        elif char == 0x29:  # ')'
            depth -= 1
            if depth == 0:
                return PDFString(out), pos + 1
            out.append(char)
        else:
            out.append(char)
        pos += 1
    raise PDFError("unterminated literal string")


def _read_hex(data: bytes, pos: int) -> Tuple[PDFString, int]:
    end = data.find(b">", pos)
    if end < 0:
        raise PDFError("unterminated hex string")
    digits = bytes(c for c in data[pos + 1:end] if c not in WHITESPACE)
    if len(digits) % 2:
        digits += b"0"
    try:
        return PDFString(bytes.fromhex(digits.decode("ascii"))), end + 1
    except ValueError:
        raise PDFError("invalid hex string")


def _read_name(data: bytes, pos: int) -> Tuple[Name, int]:
    pos += 1
    start = pos
    end = len(data)
    while pos < end and data[pos] not in WHITESPACE and data[pos] not in DELIMITERS:
        pos += 1
    raw = data[start:pos]
    decoded = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)
    return Name(decoded.decode("latin-1")), pos


def next_token(data: bytes, pos: int):
    """Return ``(token, new_pos)`` for the token starting at or after ``pos``."""
    pos = skip_ws(data, pos)
    if pos >= len(data):
        raise PDFError("unexpected end of file")

    char = data[pos]
    if char == 0x2F:  # '/'
        return _read_name(data, pos)
    if char == 0x28:  # '('
        return _read_literal(data, pos)
    if char == 0x3C:  # '<'
        if data[pos + 1:pos + 2] == b"<":
            return Keyword("<<"), pos + 2
        return _read_hex(data, pos)
    if char == 0x3E:  # '>'
        if data[pos + 1:pos + 2] == b">":
            return Keyword(">>"), pos + 2
        raise PDFError(f"unexpected '>' at offset {pos}")
    if char in b"[]{}":
        return Keyword(chr(char)), pos + 1

    start = pos
    end = len(data)
    while pos < end and data[pos] not in WHITESPACE and data[pos] not in DELIMITERS:
        pos += 1
    raw = data[start:pos]
    if NUMBER.match(raw):
        return (float(raw) if b"." in raw else int(raw)), pos
    return Keyword(raw.decode("latin-1")), pos


def parse_object(data: bytes, pos: int):
    """Parse one PDF object starting at ``pos``; return ``(value, new_pos)``."""
    token, pos = next_token(data, pos)

    if token == "<<" and isinstance(token, Keyword):
        result: Dict[Name, object] = {}
        while True:
            key, pos = next_token(data, pos)
            if isinstance(key, Keyword) and key == ">>":
                return result, pos
            if not isinstance(key, Name):
                raise PDFError(f"dictionary key is not a name at offset {pos}")
            result[key], pos = parse_object(data, pos)

    if token == "[" and isinstance(token, Keyword):
        items = []
        while True:
            peek = skip_ws(data, pos)
            if data[peek:peek + 1] == b"]":
                return items, peek + 1
            item, pos = parse_object(data, pos)
            items.append(item)

    if isinstance(token, int):
        # "num gen R" is an indirect reference.
        try:
            gen, after_gen = next_token(data, pos)
            if isinstance(gen, int) and not isinstance(gen, bool):
                keyword, after_r = next_token(data, after_gen)
                if isinstance(keyword, Keyword) and keyword == "R":
                    return Ref(token, gen), after_r
        except PDFError:
            pass
        return token, pos

    if isinstance(token, Keyword):
        if token == "true":
            return True, pos
        if token == "false":
            return False, pos
        if token == "null":
            return None, pos

    return token, pos


def serialize(value) -> bytes:
    """Serialise a parsed value back to PDF syntax (used for trailer keys)."""
    if value is None:
        return b"null"
    if value is True:
        return b"true"
    if value is False:
        return b"false"
    if isinstance(value, Ref):
        return b"%d %d R" % (value.num, value.gen)
    if isinstance(value, int):
        return b"%d" % value
    if isinstance(value, float):
        return ("%.6f" % value).rstrip("0").rstrip(".").encode()
    if isinstance(value, Name):
        out = bytearray(b"/")
        for char in value.encode("latin-1"):
            if char < 0x21 or char > 0x7E or char in DELIMITERS or char == 0x23:
                out += b"#%02X" % char
            else:
                out.append(char)
        return bytes(out)
    if isinstance(value, (PDFString, bytes)):
        return b"<" + value.hex().upper().encode() + b">"
    if isinstance(value, list):
        return b"[" + b" ".join(serialize(item) for item in value) + b"]"
    if isinstance(value, dict):
        parts = [serialize(Name(key)) + b" " + serialize(item) for key, item in value.items()]
        return b"<< " + b" ".join(parts) + b" >>"
    raise PDFError(f"cannot serialise {type(value).__name__}")


# --------------------------------------------------------------------------
# Indirect objects and streams
# --------------------------------------------------------------------------

@dataclass
class IndirectObject:
    num: int
    gen: int
    value: object
    stream: Optional[bytes]
    start: int  # offset of "num gen obj"
    end: int    # offset just after "endobj"


def read_indirect(data: bytes, pos: int,
                  resolve_length: Optional[Callable[[Ref], Optional[int]]] = None) -> IndirectObject:
    start = skip_ws(data, pos)
    num, p = next_token(data, start)
    gen, p = next_token(data, p)
    keyword, p = next_token(data, p)
    if not (isinstance(num, int) and isinstance(gen, int) and keyword == "obj"):
        raise PDFError(f"no indirect object at offset {pos}")

    value, p = parse_object(data, p)
    stream = None

    q = skip_ws(data, p)
    if isinstance(value, dict) and data.startswith(b"stream", q):
        q += 6
        if data.startswith(b"\r\n", q):
            q += 2
        elif data[q:q + 1] in (b"\n", b"\r"):
            q += 1

        length = value.get("Length")
        if isinstance(length, Ref):
            length = resolve_length(length) if resolve_length else None

        after = None
        if isinstance(length, int) and length >= 0:
            r = skip_ws(data, q + length)
            if data.startswith(b"endstream", r):
                stream = data[q:q + length]
                after = r + 9
        if after is None:
            # /Length missing or wrong: fall back to the endstream keyword.
            e = data.find(b"endstream", q)
            if e < 0:
                raise PDFError(f"object {num} {gen}: stream without endstream")
            stream = data[q:e].rstrip(b"\r\n")
            after = e + 9
        p = after

    q = skip_ws(data, p)
    end = q + 6 if data.startswith(b"endobj", q) else p
    return IndirectObject(num, gen, value, stream, start, end)


def _png_unpredict(raw: bytes, columns: int, colors: int, bpc: int) -> bytes:
    bpp = max(1, colors * bpc // 8)
    row_len = (colors * bpc * columns + 7) // 8
    out = bytearray()
    previous = bytearray(row_len)
    for i in range(0, len(raw), row_len + 1):
        kind = raw[i]
        row = bytearray(raw[i + 1:i + 1 + row_len])
        for j in range(len(row)):
            left = row[j - bpp] if j >= bpp else 0
            up = previous[j]
            up_left = previous[j - bpp] if j >= bpp else 0
            if kind == 1:
                row[j] = (row[j] + left) & 0xFF
            elif kind == 2:
                row[j] = (row[j] + up) & 0xFF
            elif kind == 3:
                row[j] = (row[j] + (left + up) // 2) & 0xFF
            elif kind == 4:
                p = left + up - up_left
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
                pred = left if pa <= pb and pa <= pc else (up if pb <= pc else up_left)
                row[j] = (row[j] + pred) & 0xFF
            elif kind != 0:
                raise PDFError(f"unknown PNG predictor {kind}")
        out += row
        previous = row
    return bytes(out)


def decode_stream(raw: bytes, info: dict) -> bytes:
    filters = info.get("Filter")
    params = info.get("DecodeParms")
    filters = [] if filters is None else (filters if isinstance(filters, list) else [filters])
    params = params if isinstance(params, list) else [params] * len(filters)

    for name, param in zip(filters, params):
        if name != "FlateDecode":
            raise PDFError(f"unsupported filter /{name} in cross-reference stream")
        raw = zlib.decompressobj().decompress(raw)
        param = param or {}
        predictor = param.get("Predictor", 1)
        if predictor >= 10:
            raw = _png_unpredict(raw, param.get("Columns", 1), param.get("Colors", 1),
                                 param.get("BitsPerComponent", 8))
        elif predictor != 1:
            raise PDFError(f"unsupported predictor {predictor}")
    return raw


# --------------------------------------------------------------------------
# Cross-reference data
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class XrefEntry:
    kind: str  # 'n' = in use at a byte offset, 'c' = compressed, 'f' = free
    a: int     # 'n': offset   'c': object stream number
    b: int     # 'n': generation   'c': index inside the object stream


def _read_table(data: bytes, pos: int):
    pos += 4  # "xref"
    entries: Dict[int, XrefEntry] = {}
    while True:
        token, after = next_token(data, pos)
        if isinstance(token, Keyword) and token == "trailer":
            pos = after
            break
        first = token
        count, pos = next_token(data, after)
        if not (isinstance(first, int) and isinstance(count, int)):
            raise PDFError("malformed xref table")
        for index in range(count):
            offset, pos = next_token(data, pos)
            gen, pos = next_token(data, pos)
            kind, pos = next_token(data, pos)
            entries[first + index] = XrefEntry("n" if kind == "n" else "f", offset, gen)
    trailer, _ = parse_object(data, pos)
    return entries, trailer


def _read_stream_section(data: bytes, pos: int):
    obj = read_indirect(data, pos)
    info = obj.value
    if not (isinstance(info, dict) and info.get("Type") == "XRef" and obj.stream is not None):
        raise PDFError(f"no cross-reference data at offset {pos}")

    raw = decode_stream(obj.stream, info)
    widths = info["W"]
    index = info.get("Index", [0, info["Size"]])
    row = sum(widths)
    entries: Dict[int, XrefEntry] = {}

    cursor = 0
    for start, count in zip(index[0::2], index[1::2]):
        for num in range(start, start + count):
            fields = []
            for width in widths:
                fields.append(int.from_bytes(raw[cursor:cursor + width], "big") if width else None)
                cursor += width
            kind = 1 if fields[0] is None else fields[0]
            second = fields[1] or 0
            third = fields[2] or 0
            if kind == 1:
                entries[num] = XrefEntry("n", second, third)
            elif kind == 2:
                entries[num] = XrefEntry("c", second, third)
            else:
                entries[num] = XrefEntry("f", second, third)
        if cursor > len(raw):
            raise PDFError("truncated cross-reference stream")
    return entries, info


def _read_section(data: bytes, base: int, offset: int):
    pos = skip_ws(data, base + offset)
    if data.startswith(b"xref", pos):
        entries, trailer = _read_table(data, pos)
        hybrid = trailer.get("XRefStm")
        if isinstance(hybrid, int):
            stream_entries, _ = _read_stream_section(data, base + hybrid)
            for num, entry in stream_entries.items():
                if num not in entries or entries[num].kind == "f":
                    entries[num] = entry
        return entries, trailer
    return _read_stream_section(data, pos)


# --------------------------------------------------------------------------
# Document
# --------------------------------------------------------------------------

#: Trailer keys carried over into the rebuilt trailer.
TRAILER_KEYS = ("Root", "Info", "ID", "Encrypt")


@dataclass
class PDFObject:
    num: int
    gen: int
    raw: bytes  # "num gen obj ... endobj"


@dataclass
class PDFDocument:
    version: str
    objects: List[PDFObject]
    compressed: Dict[int, Tuple[int, int]]  # num -> (object stream, index)
    trailer: dict
    dropped: List[int] = field(default_factory=list)  # old xref streams, linearization

    @property
    def max_num(self) -> int:
        nums = [o.num for o in self.objects] + list(self.compressed) + self.dropped
        return max(nums, default=0)


def read_pdf(data: bytes) -> PDFDocument:
    header = HEADER.search(data, 0, 1024 + 8)
    if not header:
        raise PDFError("no %PDF- header within the first 1024 bytes")
    base = header.start()

    marker = data.rfind(b"startxref")
    if marker < 0:
        raise PDFError("no startxref found")
    offset, _ = next_token(data, marker + 9)

    entries: Dict[int, XrefEntry] = {}
    trailer: dict = {}
    seen = set()
    while isinstance(offset, int) and offset not in seen:
        seen.add(offset)
        try:
            section, section_trailer = _read_section(data, base, offset)
        except (PDFError, IndexError, KeyError) as error:
            raise PDFError(
                f"cannot read cross-reference data at offset {offset} ({error}); "
                "repair the file first, e.g. `qpdf in.pdf repaired.pdf`"
            )
        for num, entry in section.items():
            entries.setdefault(num, entry)  # newest revision wins
        for key in TRAILER_KEYS:
            if key not in trailer and key in section_trailer:
                trailer[key] = section_trailer[key]
        offset = section_trailer.get("Prev")

    if "Root" not in trailer:
        raise PDFError("trailer has no /Root")

    def resolve_length(ref: Ref) -> Optional[int]:
        entry = entries.get(ref.num)
        if not entry or entry.kind != "n":
            return None
        value = read_indirect(data, base + entry.a).value
        return value if isinstance(value, int) else None

    objects: List[PDFObject] = []
    compressed: Dict[int, Tuple[int, int]] = {}
    dropped: List[int] = []

    for num in sorted(entries):
        entry = entries[num]
        if entry.kind == "c":
            compressed[num] = (entry.a, entry.b)
            continue
        if entry.kind != "n" or num == 0:
            continue

        obj = read_indirect(data, base + entry.a, resolve_length)
        if obj.num != num:
            raise PDFError(f"xref entry for object {num} points to object {obj.num}")

        info = obj.value if isinstance(obj.value, dict) else {}
        if info.get("Type") == "XRef" or "Linearized" in info:
            # Old cross-reference streams are replaced by our own; the
            # linearization dictionary would be wrong once objects move.
            dropped.append(num)
            continue

        objects.append(PDFObject(num, entry.b, data[obj.start:obj.end]))

    version = header.group(1).decode()
    return PDFDocument(version, objects, compressed, trailer, dropped)

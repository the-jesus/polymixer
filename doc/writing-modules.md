# How to write a module

A module teaches Polymixer one file format. It cuts its input into *chunks*,
says where each may go, and corrects its offsets once everything has a place.
The core does the rest. This guide builds a small module step by step; the
reasoning behind the design is in `module-system.md`.

## 1. Know your format

Answer these questions before writing code:

1. **What must be at a fixed position?** Usually a signature at byte 0. Two
   formats that both insist on byte 0 cannot be combined.
2. **How does a reader find the rest?**
   - *By offsets* (ZIP, PDF, BMP): the format is **indexed**. Let the parts
     float and correct the offsets. Sections 2 to 4.
   - *Block after block* (PNG, JPEG, WAV, WebP, AVI, MP3, FLAC, MP4, MKV, tar, ar, gzip, zstd, HTML): the format is **sequential**. Foreign
     bytes need an envelope. Section 5.
   - *At fixed positions* (filesystems, TrueCrypt): pin everything, and leave
     out what the format does not use. See `fs.py`.
3. **What does a reader do with bytes after the end?** Mostly nothing, which
   leaves room for a ZIP directory or a PDF trailer.
4. **Is there a checksum over bytes that are not yours?** Then you need a
   watch. Section 4.

The fewer bytes you pin at the start, the more formats fit beside yours: a
TrueCrypt container with a new salt leaves 64 bytes, and a PDF header has to
start within the first 1024.

## 2. A complete example

A BMP image has a header that contains, at byte 10, the offset of the pixels.
So the header is pinned, the pixels float, and one number has to be corrected.
Save this as `bmp.py` in any directory:

<!-- tests/test_guide.py runs this example -->
```python
import struct

from polymixer.chunk import Chunk
from polymixer.module import Format


class BMP(Format):
    """BMP image; the pixels may be anywhere in the file."""

    def options(self, opts):
        opts.add("file", required=True, metavar="FILE", help="Source BMP file.")

    def chunks(self):
        with open(self.opts.file, "rb") as handle:
            data = handle.read()
        if data[:2] != b"BM":
            raise Exception(f"{self.opts.file} is not a BMP file")
        start, = struct.unpack_from("<I", data, 10)

        self.header = Chunk(data[:start], at=0)
        self.pixels = Chunk(data[start:])
        return [self.header, self.pixels]

    def finalize(self, layout):
        self.header.patch(10, struct.pack("<I", layout.position(self.pixels)))
```

Try it:

```bash
polymixer --module-path DIR -l
polymixer --module-path DIR -m bmp zip -o out.bmp \
    --bmp-file=image.bmp --zip-file=samples/sample.zip
```

What happens here:

- **The file name is the module's name** and the prefix of its options:
  `opts.add("file")` in `bmp.py` becomes `--bmp-file`, and its value is
  `self.opts.file`. `opts.flag("name")` adds a switch.
- The first line of the docstring is the description in `polymixer -l`.
- **`chunks()`** reads the input and returns the pieces. Nothing has a position
  yet.
- **`finalize(layout)`** runs when every chunk has one.
- Any exception becomes an error message for the user, so say what is wrong
  with which file.

`setup()` runs before `chunks()`, once the options are known. It is the place
to check them.

## 3. Where may a chunk go?

```python
Chunk(data, at=0)                  # exactly here
Chunk(data, at=-22)                # exactly here, counted from the end
Chunk(data)                        # anywhere
Chunk(data, align=2048)            # anywhere, but at a multiple of 2048
Chunk(data, after=other)           # anywhere behind another chunk
Chunk(data, window=(0, 1024))      # start within the window
Chunk(data, window=(0, 1024), avoid=(1, 80))   # but not from 1 to 79
Chunk(data, window=(-65557, -22))  # window counted from the end
Chunk(data, at=-512, optional=True)            # there if nobody else needs the place
FillHint(at=0, size=64, filler="random")       # filler for what stays free
FillHint(at=-64, size=64)                      # the same at the end
FillHint(at=1000, size=24, extend=True)        # the file has at least 1024 bytes
```

- Ask for as little as the format allows. Every `at=` can collide with another
  module, and the user then gets an error.
- Many small chunks fill gaps better than one large one.
- An optional chunk that had to give way has `start = None` in `finalize()`.
- A chunk keeps its size. If a number is known only later, reserve room for it
  (`Chunk(bytes(8), ...)`) and patch it.
- Large files: use `map_file(path)` from `polymixer.files` instead of reading
  everything, and pass slices of it as chunk data.
- `tag=` is yours, e.g. to remember which object a chunk contains.

## 4. Correcting offsets and checksums

In `finalize(layout)`:

| Call | Purpose |
|---|---|
| `layout.position(chunk)` | where a chunk ended up |
| `layout.size` | size of the output |
| `chunk.patch(offset, data)` | overwrite bytes *within* one of your chunks |
| `layout.bytes(begin, end)` | read the output (`layout.blocks` for large ranges, in pieces) |
| `layout.watch(begin, end, callback)` | compute over bytes that are not yours |

Other modules patch their chunks too, in no particular order. So you may not
simply read foreign bytes; that raises an error. Watch them instead:

```python
def finalize(self, layout):
    layout.watch(0, 64, self.update)

def update(self, layout):
    self.header.patch(64, checksum(layout.bytes(0, 64)))
```

The callback runs once in any case, and again whenever something in the range
changes. Do not let a checksum cover itself: the result never settles, and
Polymixer stops with an error.

## 5. Sequential formats

Here foreign bytes have to be inside a block that readers skip, such as a
private chunk in PNG or `JUNK` in WAV. The `envelope` library does this
(a shortened example; WAV, WebP and AVI share this code in the library `riff.py`):

```python
class WAV(Format):
    requires = ("envelope",)

    def chunks(self):
        ...
        self.envelope = self.deps.envelope.open(
            self, at=12, head_size=8,
            head=lambda size: struct.pack("<4sI", b"JUNK", size),
            max_content=2 ** 32 - 2, multiple=2,
        )
        return [self.header, self.envelope.head]

    def wrap(self, layout):
        return [*self.envelope.close(layout), Chunk(self.rest, at=self.envelope.end)]

    def finalize(self, layout):
        self.envelope.finalize(layout)
```

- `open` reserves the head. `head(size)` builds it as soon as the size of the
  content is known. If the block ends with a checksum, add `tail_size` and
  `tail(blocks)`, which gets the content in pieces; `finalize` keeps it up to date (see `png.py`).
- `wrap(layout)` runs after `chunks()` of *all* modules has been placed.
  `close` measures the foreign bytes there, and your own remaining blocks
  follow at `envelope.end`.
- If your format consists of many independent blocks, use `spread(layout, sizes)`
  instead of `close`. It puts your blocks into the gaps between foreign bytes
  where they fit, and returns their positions (see `mkv.py`).

If your format can skip only a little at once, or needs a certain place for
another reason, implement `claim(layout)`. It runs when the fixed chunks and those with a
limited window have a position, but before all others, which then take what you
left; `layout.waiting` says which ones these are. Return chunks with `at=`. `jpeg.py` and
`gzip.py` do this, with `free_ranges` and `hop` of the `envelope` library.

`wrap()` is not limited to envelopes: return chunks from it whenever their size
depends on where others are. If you also need to know what the other modules
add in *their* `wrap()`, call `layout.run_again()` and return your chunks in
the next round. `zip.py` does this, because its directory grows if the file
gets larger than 4 GiB.

## 6. Using and writing libraries

`requires = ("badblocks",)` makes another module available as
`self.deps.badblocks`. Do not import other modules directly: they may come from
another directory. Code that only your module needs goes into a package
(`pdf/__init__.py` and `pdf/parser.py`).

A library derives from `Library` instead of `Format` and has no `chunks()`. It
may add options on behalf of the module that uses it, see
`Badblocks.add_options`.

## 7. Testing

- Combine your module with `zip`, `pdf` and `truecrypt --truecrypt-new-salt`.
  Between them they use the start, the middle and the end of the file.
- Use `-f random`. With zeros in the gaps, a wrong offset may go unnoticed.
- Swap the order of `-m`. The result must not depend on it.
- Check the output with **several real programs**, not only with your own
  parser. Readers disagree surprisingly often, and some repair broken files
  silently.
- Damage the input. The error message should name the file and the problem.

For a module that is to be bundled: put it into `polymixer/modules/`, its
sample into `samples/` with a `tools/make_sample_*.py` that generates it, its
tests into `tests/`, and mention it in the README.

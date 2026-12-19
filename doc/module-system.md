# Concept: core and module system

Status: 2026-12-12. Goal: the core provides only the
framework; everything file-specific lives in modules. Modules can depend on
each other, and there are library modules ("virtual" modules) that provide
functions only, not a file type.

## 1. What the core does – and what it doesn't

Core (`polymixer/`):

| Part | Responsibility |
|---|---|
| `chunk.py` | Chunk types: which bytes may go where |
| `layout.py` | Byte occupancy, collisions, position search (formerly `ChunkManager`) |
| `assembler.py` | Pipeline: collect → place → fill → finalize → render |
| `module.py` | Base classes `Format` and `Library`, options, dependencies |
| `loader.py` | Find modules, resolve dependencies, report errors |
| `fillers.py` | Filler interface, `zero` and `random` |
| `cli.py` | Command line, the `polymixer` command |

Not in the core: anything that knows a file format. Bad blocks, the PDF
parser, ZIP structures and cryptography move into modules.

## 2. Directory layout

```
polymixer/              core (see above)
polymixer/modules/      bundled modules
  zip.py
  pdf/                  a module may be a package if it needs several files
    __init__.py
    parser.py           formerly modules/_pdf.py
  truecrypt/
    __init__.py
    keys.py             from a password to the key of a header
  avi.py
  elf.py
  flac.py
  fs.py
  iso.py
  sqlite.py
  tar.py
  tiff.py
  zstd.py
  sevenzip.py
  shell.py
  png.py
  wav.py
  webp.py
  mp3.py
  mp4.py
  mkv.py
  badblocks/            library module, one file per filesystem; room.py marks bad blocks
  envelope.py           library module
  riff.py               library module of wav, webp and avi
pyproject.toml          provides `polymixer` (pip install -e .)
tests/  tools/  samples/  doc/
```

Additional module directories (own modules outside the repo) via
`--module-path DIR` or the `POLYMIXER_PATH` environment variable.

## 3. Modules

Two kinds with a common base `Module`:

```python
from polymixer import Format, Library, Chunk

class Badblocks(Library):
    """No chunks, only functions for other modules."""
    def usable_regions(self, badblocks, total_blocks): ...
    def read(self, path): ...
    def add_options(self, opts, default_blocksize=1024):
        opts.add("badblocks-file", help="...")
        opts.add("badblocks-size", type=int, default=default_blocksize)


class TrueCrypt(Format):
    requires = ("badblocks",)

    def options(self, opts):
        opts.add("file", required=True)          # becomes --truecrypt-file
        opts.add("password")
        opts.flag("new-salt")
        self.deps.badblocks.add_options(opts)   # --truecrypt-badblocks-file ...

    def chunks(self):
        regions = self.deps.badblocks.usable_regions(...)
        ...
```

Rules:

- **Name = file or directory name.** No `name` attribute needed any more.
- **Options are prefixed with the module name automatically.** `opts.add("file")`
  in module `zip` yields `--zip-file`; the value is in `self.opts.file`. This
  rules out collisions between modules. A library can add options *for* a
  module (see the bad-block example above): fs and truecrypt each get their
  own bad-block list but share the same logic.
- **Modules do not import each other**; they receive their dependencies via
  `self.deps`. This also makes modules from foreign directories work without
  Python import paths having to line up.
- Helper files *inside* a module package (e.g. `pdf/parser.py`) use normal
  relative imports. Only when a second module needs the PDF parser does it
  become a library of its own.

## 4. Loading and dependencies

- The loader loads **only** the modules selected with `-m` plus their
  dependencies, transitively, in topological order.
- Errors name the modules involved:
  - `module 'truecrypt' requires 'badblocks', which was not found`
  - `dependency cycle: a -> b -> a`
  - `module 'truecrypt' is unavailable: No module named 'cryptography'`
    (a broken or incomplete module does not take the others down)
- Libraries need not be activated with `-m`, but can be (e.g. a library that
  contributes an extra filler).
- `polymixer -l` lists formats and libraries separately, with a short
  description (first docstring line) and their dependencies.
- Possible later: an **activation dependency** (`needs_active = ("x",)`,
  "I only make sense if x is in the file as well"). Not needed for now.

## 5. Chunks

One class instead of two, data as a buffer instead of `data` + `offset`:

```python
Chunk(data, at=0)                 # fixed
Chunk(data, at=-22)               # fixed, counted from the end of the file
Chunk(data, window=(0, 1024))     # anywhere within the window (start)
Chunk(data, window=(-65557, -22)) # window counted from the end
Chunk(data)                       # anywhere
Chunk(data, after=header)         # anywhere after another chunk
```

- `data` is `bytes`, `bytearray` or a `memoryview` onto a mapped file. The size
  is `len(data)`. `offset` goes away (slicing).
- `tag`: free for the module (replaces `extra`); the core ignores it.
- `after=`: declarative instead of a hook. Today the PDF module needs a hook
  only to move every object's window behind the header once the header is
  placed.
- The core sets `module` itself; modules no longer write `module=self`.

**Fill hint** (new): `FillHint(at=0, size=64, filler="random")`. The region
belongs to nobody and other chunks may land in it; whatever stays free is
filled with the requested filler. TrueCrypt needs this for the new salt:
today `-f zero` yields a salt of zero bytes.

Added later for the backup headers of TrueCrypt: chunks with `optional=True`, hints
with a negative position, and hints with `extend=True`. A negative position is
always exact: with a chunk at -131072, the file ends 128 KiB behind its start,
even if nothing else is there.

## 6. Pipeline, watches and patches

Fixed, overridable methods with a clear contract instead of string hooks:

| Phase | Method | May | Receives |
|---|---|---|---|
| 1 | `chunks()` | return chunks | – |
| 2 | `placed(chunk, start)` | remember own state | **own** chunks only |
| 3 | `finalize(layout)` | patch own chunks, register watches | read-only layout |
| 4 | watch callbacks | patch own chunks | read-only layout |
| 5 | `written(path)` | post-processing, verification | output path |

Modules that compute over bytes they do not own (TrueCrypt re-encrypts its
header with whatever ends up in the salt; PNG checksums a foreign payload)
ask the core to tell them when those bytes change:

```python
class TrueCrypt(Format):
    def finalize(self, layout):
        layout.watch(0, 64, self.reencrypt)     # "tell me when the salt changes"

    def reencrypt(self, layout):
        salt = layout.bytes(0, 64)
        self.header.patch(0, encrypt(self.clear_header, salt))

class Shell(Format):
    def finalize(self, layout):
        self.header.patch(0, b"#!/bin/bash\ntail -c+%d ..." % offset)
```

How the core runs it:

1. Everything is placed and the gaps are filled.
2. Every module's `finalize` runs once, in any order.
3. Every watch callback runs once (so it computes even if nothing changes).
4. Every patch that actually changes bytes is queued. The core calls every
   watcher whose range overlaps a queued change, and repeats until the queue
   is empty.

So the result no longer depends on the order of `-m`. Example: the shell
writes into [0, 64) → TrueCrypt re-encrypts and writes [64, 512) → PNG,
watching its payload, recomputes the CRC → nothing changes any more. Today
`-m truecrypt shell --truecrypt-new-salt` yields a broken container because
TrueCrypt reads the salt before the shell has written it (covered by an xfail
test that this design turns green).

Rules that make it reliable:

- **Writes go through `chunk.patch(offset, data)` only.** Chunk data is
  read-only after placement (`memoryview(..., readonly)`), so a module cannot
  bypass change tracking by accident. A patch never changes a chunk's size.
- **Only real changes raise events.** Writing the same bytes again is silent;
  this is what makes the loop terminate.
- **Foreign bytes are only readable inside a watched range.** `layout.bytes(a, b)`
  over foreign bytes that the caller does not watch is an error, so nobody can
  silently compute with stale data.
- **No fixpoint, no output.** If the loop has not settled after a fixed number
  of rounds (e.g. a CRC that covers its own field, or two modules encrypting
  each other), the core aborts and names the parties:
  `no stable result after 10 rounds: png [41, 4194345) <-> truecrypt [64, 512)`.

`layout` is the **only** view of the result (replaces access to
`chunk_manager.tree` and `manager[a:b]`): `layout.position(chunk)`,
`layout.size`, `layout.bytes(a, b)`, `layout.chunks(module=None)`,
`layout.foreign_extent(self)`, `layout.watch(a, b, callback)`.

## 7. Fillers

Core: the interface plus `zero` and `random` (both format-agnostic). A module
can offer additional fillers (`fillers = {"pattern": PatternFiller}`), which
then become selectable with `-f`.

## 8. Sequential formats and envelopes

Two kinds of formats behave very differently towards foreign data:

| Kind | Examples | Gaps and foreign bytes |
|---|---|---|
| **Indexed** | ZIP, PDF, filesystems, TrueCrypt | don't matter: readers jump via offsets |
| **Sequential** | PNG, JPEG, RIFF/WAV/AVI, MP4, Ogg | every byte must belong to one of the format's blocks |

A sequential reader reads a block header, skips the block's length and expects
the next header right there. Foreign bytes in between break the file. Every
such format, however, has blocks that readers skip without understanding them
(PNG ancillary chunks such as `prIv`, RIFF `JUNK`, MP4 `free`, JPEG `COM`).
An **envelope** is such a block wrapped *around* foreign bytes:

```
[head]   foreign bytes (e.g. TrueCrypt)   [tail]
type +   content: whatever lies here,     checksum or
length   including filler bytes           nothing
```

Example, PNG + TrueCrypt with a new salt:

```
0        33     41        64        512                 4 MiB
| PNG    | head |  (salt) | TC head | ... TC data ... | CRC | IDAT | IEND
  sig,     len,   '------------- envelope content ------'
  IHDR     "prIv"
```

The PNG reader skips the unknown `prIv` block and finds `IDAT`; TrueCrypt
finds its salt, header and data where it expects them.

### What it takes

1. **An extra placement round.** The head must sit *right before* the
   foreign bytes, whose position is known only after placement. After the
   regular round the core asks sequential modules `wrap(layout)` for more
   chunks, which may be pinned with `before=` / `after=` to foreign chunks.
   **Built** (ahead of schedule, with the PNG rebuild -- see "Implementation
   steps" below): `Format.wrap(layout)` runs once every chunk from the
   regular round (including other modules' flexible ones) has a final
   position. It is not pinned to running exactly once more, either: a
   module calls `Layout.run_again()` from inside `wrap()` to ask for
   another round, once its own new chunks have a position too; the core
   keeps calling only the modules that asked, round after round, until a
   round passes where nobody does (bounded, like `Layout.watch()`'s
   fixpoint loop, with the culprits named if it never settles). There is no
   `before=` on `Chunk` yet -- with positions already known by `wrap()`
   time, PNG just computes the exact `at=` itself; `before=` would only
   earn its keep once a module needs to pin something ahead of a chunk
   whose position is *not* yet known, which hasn't come up.
2. **Late values.** The length follows from positions (`patch` in
   `finalize`); the checksum depends on foreign bytes that may still change
   (e.g. TrueCrypt re-encrypting), so it is kept current with a `watch`
   (section 6).
3. **Merging.** Several foreign regions get several envelopes, with the
   format's own blocks in between. If there is no room for tail + next head
   between two regions, or none for a head in front of a region, the
   envelopes merge into one; whatever lies in between becomes content.
4. **Format limits.**

   | Format | Head | Tail | Max. content | Notes |
   |---|---|---|---|---|
   | PNG | 8 B | CRC32, 4 B | 2 GiB | not between two `IDAT` chunks |
   | RIFF/WAV, WebP | 8 B | – | 4 GiB | padded to an even length |
   | AVI | 20 B | – | 4 GiB | an `INFO` list, because ffmpeg refuses a large `JUNK` in front |
   | MP3 | 20 B | – | 256 MiB | a frame in the ID3 tag |
   | FLAC | 8 B | – | 16 MiB | a metadata block; several if there is more |
   | MP4 | 8 B | – | 4 GiB (64-bit size: more) | |
   | ar (.deb) | 60 B | – | 9.3 GiB | even length; the file has to end with a member |
   | HTML | 10 B | 11 B | – | a `<noframes>` element; need not end at the end of the file |
   | gzip | 16 B | 10 B | 64 KiB | an extra field in an empty member |
   | JPEG | 4 B | – | 64 KiB | larger regions need a new head every 64 KiB, *inside* the foreign data |

   The JPEG case works only if the foreign format leaves room at exactly
   those spots – e.g. a TrueCrypt container with bad blocks there. So `jpeg`
   does not use `close` or `spread`: in `Format.claim(layout)`, before any
   chunk without a limited window is placed, it puts the image as close to the
   start as possible, and everything that floats ends up behind it. `gzip` has
   the same limit, but cannot have anything behind its end. It reserves a grid
   of borders there, between which the floating chunks have to fit.
5. **Trailing data.** Almost all readers ignore bytes after the last block
   (`IEND`), so foreign data at the end of the file (ZIP directory, PDF
   trailer) needs no envelope.

### Who does what

```python
class PNG(Format):
    requires = ("envelope",)

    def chunks(self):
        self.envelope = self.deps.envelope.open(
            self, at=ihdr_end,
            head_size=8, head=lambda size: struct.pack(">I4s", size, b"prIv"),
            tail_size=4, tail=lambda blocks: ...,       # the CRC
            max_content=2**31 - 1,
        )
        return [own_start, self.envelope.head]

    def wrap(self, layout):
        return [*self.envelope.close(layout), Chunk(self.rest, at=self.envelope.end)]

    def finalize(self, layout):
        self.envelope.finalize(layout)
```

| Task | Who |
|---|---|
| What head and tail look like, limits | the format module (PNG, WAV, ...) |
| Find foreign regions, merge them, create head/tail chunks, fill in lengths, keep checksums current | library module `envelope` |
| Second placement round, `before=` / `after=`, `watch` / `patch` | core |

The library (`polymixer/modules/envelope.py`) is used by `png`, `riff` (for `wav`, `webp` and `avi`), `mp3`, `flac`, `mp4`,
`mkv`, `tar`, `ar`, `zstd` and the stealth mode of `pdf`. `close` makes one envelope that spans all foreign bytes; `spread` makes
several, with the format's own blocks in the gaps between (point 3). All of them
use it. If blocks fit in front of all foreign bytes, they come first. `mp4` even divides
its main block (`mdat`); each piece needs a head of its own unless it follows the previous
one (`apart`). If an envelope would be larger than `max_content`, both functions add more
of them where there is room for a head. `flac` reserves such places in `claim()`.

## 9. Cleanup along the way

- `modules/random.py` is gone. Its purpose – stressing placement with many
  random chunks – is now a seeded test that checks: nothing overlaps, every
  window is respected, gaps are filled exactly.
- `filesystem/` becomes the library module `badblocks` (done in step 2, as
  the first user of dependencies). The truecrypt option
  `--truecrypt-badblocks-size` is now `--truecrypt-blocksize`, like that of
  `fs` (formerly `ext2`).
- `modules/_pdf.py` becomes `modules/pdf/parser.py` (done in step 4).
- `main.py` is replaced by `polymixer` / `python -m polymixer`.

## 10. Implementation steps

Each step is one commit; the tests pass after every step.

1. Package layout `polymixer/`, `pyproject.toml`, `polymixer` command. Modules
   unchanged, only moved.
2. New module API (`Format`, `Library`, prefixed options, `deps`) and a loader
   with dependencies. Port all modules (there are only six).
3. A single `Chunk` type, `after=`, `FillHint`, the `layout` view, watches
   and patches. The xfail test for `-m truecrypt shell` with a new salt turns
   green; new tests for PNG + TrueCrypt in both orders (with a generated
   sample PNG) and for the "no stable result" error.
4. PDF as a module package (`badblocks` already became a library in step 2).
   Done: `polymixer/modules/pdf/__init__.py` (the module) and `parser.py`.
5. Update the README and a module guide ("how to write a module").
6. Later: second placement round and the `envelope` library; port PNG to it
   (section 8).

Step 4's PNG rebuild (step 3 left it unported) turned out to need the
second placement round (step 6) from the start: a single envelope sized by
searching for a free slot during the normal round broke as soon as a free,
unclaimed gap preceded the real foreign bytes (`--truecrypt-new-salt`
leaves exactly that at bytes 0-63). So `Format.wrap(layout)` and the
assembler's second round (section 8, point 1) landed together with the PNG
rebuild, ahead of schedule; see `doc/status.md`. The `envelope` library followed with
the second sequential format, WAV, and the module guide (step 5) is
`doc/writing-modules.md`.

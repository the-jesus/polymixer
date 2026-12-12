# Project status and open work

Status: 2026-12-12. This file collects what is not written down elsewhere:
the samples, known problems and the work that is still open. The design itself is in `doc/module-system.md`.

## Setting up a new machine

```bash
pip install -e '.[test]'      # intervaltree, cryptography, pytest; the `polymixer` command
python -m pytest              # 191 tests
```

The PDF tests additionally need the readers `qpdf`, `pdftotext` (poppler),
`mutool` (mupdf) and `gs` (ghostscript); without them those tests are
skipped. The scripts in `tools/` (see the README) use `zip`, `unzip`, `qpdf`,
`cryptsetup` and e2fsprogs.

## Open work

In order of priority:

1. **Fillers from modules** (section 7 of the concept): a module offering
   extra fillers for `-f` is designed but not implemented.
2. **Optional PDF "stealth" mode:** wrap foreign bytes in dummy PDF stream
   objects so a linear scan sees a clean PDF.
3. **Native VeraCrypt with other ciphers:** volumes using Twofish, Serpent or
   a cascade cannot be re-salted; the native code only knows AES-XTS.
4. **Tests for encrypted PDFs.** They already work: checked by hand with a
   user password, RC4 (40 and 128 bit) and AES (128 and 256 bit), with and
   without object streams, in all four readers. Missing are tests for this
   (`qpdf --encrypt` makes the input) and a password argument for
   `tools/check-pdf.sh`. Hybrid PDFs (an xref table plus `/XRefStm`) are
   untested as well.
5. **New formats.** Tried by hand with random foreign bytes, best first:
   - **MP4**: a `free` box, content from byte 40; `stco`/`co64` offsets have to
     be adjusted.
   - **ISO 9660**: the first 32 KiB are unused. Together with TrueCrypt, the
     files in the image would have to move.
   - **SQLite**: free pages may contain anything. Its 100-byte header collides
     with TrueCrypt's.
   - **tar**: foreign bytes as a member; its header collides with TrueCrypt's.
   - **ELF** (not tried): the ELF64 header is as large as the TrueCrypt salt.
     Needs aligned chunks in the core.
6. **No CI.**

### Done: the PNG module, and an extra placement round

`polymixer/modules/png.py` is rebuilt on `Chunk`/`Layout`. First attempt
(now superseded): a single envelope sized by searching for a free slot
during the normal placement round. That heuristic broke as soon as a free,
*unclaimed* gap preceded the real foreign bytes -- exactly what
`--truecrypt-new-salt` leaves at bytes 0-63 (a `FillHint`, not a real
chunk) -- because it guessed the envelope's end from the first free slot it
found, which sat inside that gap, not at the real end of TrueCrypt's header
and data further out.

The actual fix is the extra placement round from `doc/module-system.md`
section 8: `Format.wrap(layout)` (`polymixer/module.py`), called by
`polymixer/assembler.py` only once every chunk from every module's
`chunks()` -- including other modules' flexible ones -- has a final
position. PNG's `chunks()` now only pins the signature, IHDR and (as a
placeholder patched later) the envelope head's 8 bytes; `wrap()` reads the
real foreign span off the layout and places the envelope's CRC and its own
remaining data with exact `at=` positions, no guessing. This is correct for
any arrangement: one contiguous foreign chunk, several with gaps in between
(absorbed into the envelope's content, like any other filler), or bytes
left unclaimed in front of them.

`wrap()` is not hard-coded to run exactly twice overall (once for
`chunks()`, once for `wrap()`): a module calls the new `Layout.run_again()`
from inside `wrap()` to ask for another round, once its own new chunks
(and everything else's) have a position too. The core keeps calling only
the modules that asked, round after round, until a round passes where
nobody does -- any number of modules, any number of rounds, including one
that only decides it needs a third round once it has seen the result of
its second. A module that always asks for more is reported by name instead
of looping forever (`MAX_WRAP_ROUNDS` in `polymixer/assembler.py`), the
same rule `Layout.watch()`/`settle()` already use for a checksum that never
stabilises. PNG itself only ever needs one round and never calls
`run_again()`; the mechanism is generic core behaviour, exercised directly
in `tests/test_assembler.py` (`test_wrap_run_again_*`) rather than through
PNG, since PNG has no current use for more than one round.

`Layout.resolve_end_chunks()` (moving end-relative chunks, e.g. a ZIP
central directory, behind everything else) now runs *after* every `wrap()`
round instead of as part of the first round, because a later round can
still add bytes after whatever an earlier one placed. A chunk still at a
negative position when `wrap()` runs is recognisable as "meant to be found
by jumping to an offset, not by walking blocks" -- PNG treats it as
trailing data needing no envelope (section 8, point 5); `tests/test_png.py`
covers PNG, including the TrueCrypt-new-salt case in both module orders,
which now works instead of being rejected.

Since then, the envelope has moved into the library `envelope`, which `wav`
uses as well. "Several foreign regions get several envelopes, with the format's
own blocks in between" (section 8, point 3) is not built; neither needs it.

### Known smaller issues

- `Layout.resolve_end_chunks()` would silently split a chunk that reaches
  across position 0. Valid input never produces one; an explicit error would
  be better.
- `Format.placed()`/`observe_all` are unused by any bundled module now --
  `png.py` reads positions off `layout.chunks()` directly in `wrap()`
  instead, which didn't exist as a hook when `placed()`/`observe_all` were
  designed. `tests/test_assembler.py` still uses them directly to assert
  core placement behaviour, so they stay; worth revisiting whether modules
  still need them once a second sequential format exists.
- The shell stub does not quote `$0`, so the output does not run from a path
  with spaces.
- The output is assembled in memory, so large containers need as much RAM.

## Samples (`samples/`)

Everything here except `sample.sh` is generated by `tools/make_sample_*.py`.
The encrypted containers use the password **`test`**.

| File | What it is |
|---|---|
| `sample.tc` | TrueCrypt, 1 MiB, AES-XTS, KDF RIPEMD-160 / 2000 iterations (magic `TRUE`), ext2 inside |
| `sample.vc` | VeraCrypt, 1 MiB, AES-XTS, KDF SHA-512 / 500000 iterations (magic `VERA`), ext2 inside |
| `sample.zip` | ZIP with 62 entries, stored and deflated |
| `sample*.pdf` | plain, object streams, incremental update, linearized |
| `sample.png` | 64x64 RGB gradient |
| `sample.wav` | half a second of 440 Hz, 8 kHz, 16 bit, mono |
| `sample.sh` | input for the shell module; prints a greeting |

## Other directories

- `doc/possible-formats.md`: notes on candidate formats and ideas
  for hiding data in them.
- `out/`: generated files, ignored by git.

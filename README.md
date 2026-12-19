# Polymixer — Polyglot File Generator

## Overview
Polymixer combines several files into a single *polyglot* — one file that is
valid in several formats at once, for example a working ZIP archive that is
also a mountable TrueCrypt/VeraCrypt container, or a shell script that is also
an encrypted volume.

Each format is a self-contained **module**. A module parses its input and hands
the core a set of *chunks*; the **assembler** places those chunks (some pinned,
some free to float), fills the gaps and writes the result.

## Prerequisites
- Python 3.9 or newer
- `intervaltree` and `cryptography` (installed automatically, see below)

## Installation
```bash
pip install -e '.[test]'     # provides the `polymixer` command
```
Without installing, `python -m polymixer ...` works from the project directory
as long as the dependencies are available.

## Usage
```bash
polymixer -o output.bin -m zip truecrypt \
    --zip-file=samples/sample.zip \
    --truecrypt-file=samples/sample.tc
```

List everything that is available:
```bash
polymixer -l            # list discovered modules
polymixer -m zip -h     # global + module-specific help
```

### Global options
- `-o, --output FILE` — output file (required).
- `-m, --modules …` — modules to apply, in order.
- `-f, --fill {zero,random}` — how to fill the gaps between chunks
  (`-r` is a shortcut for `--fill random`).
- `-l, --list-modules` — list modules and exit.

### Example: shell + encrypted container polyglot
The shell stub lives in the container's salt region, so the header must be
re-salted to stay valid:
```bash
polymixer -o poly.sh -m shell truecrypt -f random \
    --shell-file=samples/sample.sh \
    --truecrypt-file=samples/sample.tc \
    --truecrypt-new-salt --truecrypt-password=test
```
The result runs as a script (`bash poly.sh`) and still mounts with the password.

### Example: ZIP + PDF + encrypted container
```bash
polymixer -o triple.bin -m zip pdf truecrypt -f random \
    --zip-file=samples/sample.zip \
    --pdf-file=samples/sample.pdf \
    --truecrypt-file=samples/sample.tc \
    --truecrypt-new-salt --truecrypt-password=test
```
The PDF's objects fill the space around the container data, and its header
becomes part of the container's salt. Its xref/trailer sits at the very end and
doubles as the ZIP archive comment.

## PDF notes
- Any PDF works as input: classic xref tables, object/xref streams (PDF 1.5+),
  incremental updates and linearized files. Damaged files should be repaired
  first (`qpdf in.pdf repaired.pdf`).
- The `%PDF` header floats within the first `--pdf-header-window` bytes
  (default 1024).
- If the header does not land at byte 0, readers disagree on what the xref
  offsets are relative to. `--pdf-offsets` chooses whom to serve:

  | Value | Offsets count from | Read by |
  |---|---|---|
  | `both` (default) | one xref section each | all four |
  | `header` | the `%PDF` header | qpdf, Poppler, MuPDF |
  | `file` | the start of the file | Ghostscript (Poppler and MuPDF cope) |

  `both` needs some 70 to 200 bytes in front of the header (more if the trailer
  is long), so the header may move back a little, and adds a second xref
  section. With the header at byte 0 the setting makes no difference. Some
  readers print a "garbage before header" warning in any case.
- Older MuPDF versions (e.g. 1.23 in Ubuntu 24.04) repair every file that does
  not start with `%PDF`. This works for most PDFs, but not for encrypted ones
  with object streams.
- Encrypted PDFs stay encrypted and open with the same password.
- `--pdf-stealth` wraps the other formats' bytes in PDF stream objects of their
  own. From the first byte to the last, the file then consists of regular PDF
  objects, and no reader finds anything between them. The header has to be at
  byte 0, so this does not work together with formats that begin there (shell,
  PNG, SQLite, ...); it does with ZIP, ISO, ext2/3/4 and TrueCrypt
  (`--truecrypt-new-salt`). It is no protection against a closer look: streams
  that nothing refers to are unusual, and programs that rewrite the PDF remove
  them.
- `-f zero` keeps the PDF tidy, because NUL bytes are PDF whitespace.
- `tools/check-pdf.sh FILE` validates a file with all four readers.

## ZIP notes
- ZIP64 archives work as input: entries from 4 GiB on and more than 65534 of
  them. The output uses ZIP64 exactly where it is needed, which may also be
  because the other formats push the ZIP beyond 4 GiB.
- 7-Zip looks for the start of an archive only near the beginning of the file.
  If the first ZIP entry comes many megabytes later, it does not recognise the
  file; `unzip`, Python and others, which start from the end, do.
- Many formats are ZIP archives. These work with the `zip` module: `.jar` files (Java, also
  signed ones), `.epub` (tested with Calibre), and Python programs, i.e. archives with a
  `__main__.py`. Start the latter with `python output.pyz`; a `#!` line in front of the archive gets lost.
- Documents (`.docx`, `.xlsx`, `.odt`, `.ods`) in **modern LibreOffice** (24.2, 26.2) need `--zip-conceal`
  (see below); the normal output, with the other formats in gaps between the entries, is rejected. Older
  LibreOffice (7.4) still opened it. Microsoft Office has not been tested. `.jar`, `.epub` and Python
  programs do not need `--zip-conceal`.

### `--zip-conceal`
- Hides the other formats **inside** the entries' declared compressed size instead of in open gaps, so a
  strict reader sees a gap-free archive from byte 0 to the directory. A deflated entry stops decoding at its
  end marker and ignores the bytes behind it, up to the declared size.
- With it, a `.docx` or `.xlsx` can at the same time be, for example, a PDF (tested: LibreOffice opens the
  document, `pdftotext` reads the PDF).
- The ZIP **owns byte 0 and the end of the file**: the directory has to be the last thing, so the other
  formats must leave the start and the end free. A format that needs the end only fits if it gives the end
  up. A **TrueCrypt/VeraCrypt container** does so with `--truecrypt-headers=main --truecrypt-hidden-headers=none`
  (and its password, so the module knows where the data ends): the backup header area then falls away, and
  the file ends at the container's data. Tested: a `.docx` that LibreOffice opens and `cryptsetup`/VeraCrypt
  mounts at the same time. The error names how many bytes are in the way.
- `--zip-cover` owns byte 0 with a tiny throwaway entry (named `x`), so the first real entry need not sit
  there and whatever a format needs right at the front lands inside the cover's compressed size. `.odt`/
  `.ods`/`.epub` require their own first entry, so the cover is not for them.
- Every entry that has foreign bytes behind it must be **deflated**. A stored entry (the `mimetype` of
  `.odt`/`.epub`, the `META-INF/` directory entry of some `.jar`s, an uncompressed Python archive) hands the
  bytes out as its content, so a format fits only where no entry is stored in front of its bytes. On their
  own, all of these work.
- Encrypted entries made by `zip -e` cannot have foreign bytes behind them either, because their password
  would no longer be accepted; there is an error. Without `--zip-conceal` they work.
- `zipinfo -l` shows a compressed size larger than the uncompressed one, and **7-Zip** warns about "data
  after the end of the payload data" (but still extracts). Other tools accept it silently.

## PNG notes
- Animations (APNG) work in browsers. ffmpeg only recognises one if its first picture is in the
  first 2 KB or so, and reads a still image otherwise; `ffmpeg -f apng -i FILE` helps.

## WAV notes
- Classic WAV files up to 4 GiB in total, with any sample format. RF64 is not
  supported.

## Media files in gaps
If there are gaps between the other formats' bytes, e.g. the bad blocks of a container or the 32 KiB in front of
an ISO image, parts of a PNG, WAV, WebP, AVI, FLAC, MP3, MP4, MKV or WebM file go there, and the output gets smaller.
How large a gap has to be depends on what cannot be divided:

| Format | Cannot be divided | Always behind the other formats |
|---|---|---|
| MP4, MOV | a chunk (usually less than a second of audio or video), the index `moov`; a file with fragments: each of them; with the index `sidx` (DASH): everything behind that | nothing |
| MKV, WebM | a cluster (a few seconds) | nothing |
| PNG, WebP | an image, or one picture of an animation | nothing |
| WAV | the sound | nothing |
| AVI | the video | further parts of files of more than 1 GiB |
| FLAC, MP3 | title, cover, ... | the audio |

Everything keeps its order, so a part that does not fit also keeps back what follows it.

## MP3 and FLAC notes
- The other formats are in the ID3 tag of an MP3 file (up to 256 MB in total), or in
  metadata blocks of a FLAC file. Such a block contains at most 16 MB, so no part of another format that
  cannot be divided may be larger, e.g. an encrypted container without bad blocks. For more, put the audio
  into an MKA file and use the module `mkv`: `ffmpeg -i in.flac -c copy out.mka`.
- Title, cover and so on are kept. If an MP3 file has only the old tag at its end
  (ID3v1), it becomes a new one at the start.
- What other formats have at the end of the file comes behind the audio. Some
  players decode a fraction of a second of noise from it in MP3, and `flac -t`
  reports an error after it has decoded everything. The less there is, the
  better: use `--truecrypt-headers=main --truecrypt-hidden-headers=main`.
- Programs that edit the tags may remove the other formats.

## WebP notes
- Lossy, lossless, transparent and animated images. The simple kind of file
  becomes an extended one, because only that has room for other data; the image
  itself stays the same.

## AVI notes
- With any codec, also files of more than 1 GiB (OpenDML). The data of the other
  formats can be up to 4 GiB.
- Interrupted recordings need to be repaired first:
  `ffmpeg -i in.avi -c copy out.avi`.

## MP4 notes
- Besides MP4, the same module takes MOV, M4A, M4V and 3GP files, with the index
  (`moov`) at either end, and fragmented ones (DASH). Not supported are tracks
  with DRM, compressed `moov` boxes of old QuickTime files, and HEIF/AVIF images.
- The result may be larger than 4 GiB; the offset tables are widened if needed.

## MKV and WebM notes
- One module for both, including live recordings without sizes or an index.
- `--mkv-place` chooses where the foreign bytes go:
  - `spread` (default): several `Void` elements, with the video in the gaps
    between the other formats' bytes. It can disappear completely into the bad
    blocks of a TrueCrypt container. A gap has to be as large as a cluster of
    the video, i.e. usually a few seconds; `mkvmerge --cluster-length` makes
    smaller ones.
  - `segment`: one `Void` at the start of the segment, then the video.
  - `header`: one in the EBML header. The positions in the segment stay as
    they are, but Chromium refuses such files.
- The first two work in FFmpeg, mpv, VLC, GStreamer, MKVToolNix, Firefox and
  Chromium. Chromium may not know the length of a live recording that does not
  state it.

## ISO notes
- The first 32 KiB of an ISO 9660 image are unused, so almost every other
  format fits in front: a TrueCrypt container, a PDF, a PNG or a shell script.
- `--iso-place=move` (default) keeps only the volume descriptors in place (a few
  sectors from 32 KiB on). Files and directories go where there is room, e.g.
  behind a TrueCrypt container or into its bad blocks. Rock Ridge, Joliet and
  starting from CD/DVD (BIOS and UEFI, tested with GRUB and ISOLINUX) keep
  working. Data that no directory mentions is left out.
- `--iso-place=keep` leaves the image as it is, with the other formats in front
  and behind. Use it for images that also start from a USB stick (most Linux
  distributions) and for images with UDF. They do not fit together with
  TrueCrypt.
- 7-Zip warns about "data after the end of archive" if another format needs
  the end of the file; it extracts everything nevertheless.

## SQLite notes
- The pages of the database move to where there is room, and the pages in
  between, which contain the other formats, count as free. `PRAGMA
  integrity_check` finds nothing unusual.
- **The output is read-only for SQLite**, because it would otherwise store new
  data in the free pages and destroy the other formats.
  `--sqlite-writable` lifts this.
- Fits together with ZIP, PDF and ISO, and with an ext2/3/4 image if the
  database has pages of 512 or 1024 bytes (`PRAGMA page_size=1024; VACUUM;`) and
  the image has enough bad blocks. The database needs the first 100 bytes of the
  file, so it cannot be combined with PNG or other formats that begin there, and
  with TrueCrypt only with `--truecrypt-headers=backup`.
- What was in free pages before is not copied. Deleted rows may still be in
  pages that are in use, as in the source; `VACUUM` removes them.
- `--sqlite-place=keep` leaves the pages where they are. This is needed for
  databases with `auto_vacuum`.
- Close the database first: changes that are still in a `-wal` or `-journal`
  file are reported as an error.

## tar notes
- The other formats are in additional members. They have the header of the last
  regular file, which replaces them when the archive is extracted, so only the
  original files are left. `tar -t` does list them, as a file that appears more
  than once.
- `--tar-name NAME` gives them a name of their own instead.
- Not compressed archives only: unpack `.tar.gz` and the like first.
- Fits together with ZIP, PDF, ISO and ext2/3/4. With TrueCrypt it needs
  `--truecrypt-headers=backup`, because both want their header at the start.

## ELF notes
- Programs and shared libraries for Linux and other systems with ELF, 32 and 64
  bits. The output is executable and runs like the original: `./out.zip`.
- Only the first 64 bytes have to be at the start, exactly the salt of a
  TrueCrypt container. So one file can be a program, a container
  (`--truecrypt-new-salt`), an ISO, a PDF and a ZIP.
- Data appended to a program (AppImage, self-extracting archives, PyInstaller) is
  left out, with a warning. Such programs do not work afterwards.
- `strip` and similar programs write the file anew and remove the other formats.

## zstd and LZ4 notes
- One module, `zstd`, for both. The other formats are in skippable frames, which
  are an official part of both formats, so decompressors do not even warn.
- A `.tar.zst` or `.tar.lz4` can still be unpacked directly. GNU tar recognizes
  zstd by the file name, but for LZ4 it needs to be told: `tar -I lz4 -xf FILE`.
- Such a frame starts with 8 bytes, so it fits together with TrueCrypt
  (`--truecrypt-new-salt`). It holds at most 4 GiB.

## 7z notes
- The module is called `sevenzip`. Only the first 32 bytes have to be at the
  start, so it fits together with TrueCrypt (`--truecrypt-new-salt`).
- Archives with an encrypted list of files (`7z -mhe`) work, but their data has
  to stay at the start. So they cannot be combined with TrueCrypt or PDF.
  If only the files are encrypted, there is no such restriction.
- 7-Zip warns about "data after the end of archive" and extracts everything.
  Together with an ISO it decides by the name: call the file `.7z`.
- py7zr ignores where the data is and reports wrong checksums if it had to be
  moved. 7-Zip and bsdtar are fine.
- Self-extracting archives and those in several parts are not supported.

## JPEG notes
- The image goes as close to the start as possible; if no other format needs a
  place there, the output begins exactly like the source. Baseline and
  progressive images both work, and so do Exif data, color profiles and several images in a file.
- JPEG can skip at most 64 KiB at once. So a filesystem or a container has
  to leave enough room in one piece near its start:

  | With | Largest image |
  |---|---|
  | ZIP, PDF | any |
  | ISO | any, unless its directories need more than 64 KiB; then about 32 KiB |
  | TrueCrypt (`--truecrypt-new-salt`) | about 60 KiB, with `--truecrypt-no-hidden` 127 KiB |
  | TrueCrypt, formatted with `mkfs.vfat -R 8192` or `mkfs.exfat -b 4M` inside | about 4 MiB (needs the password) |
  | TrueCrypt with NTFS or a small FAT inside, and `--truecrypt-make-room=5M` | as much as you ask for |

- The parts of a progressive image can be in several places. `jpegtran -progressive`
  converts an image without loss.
- Programs that go by the name of a file, e.g. MuPDF, need the right one (`.jpg` or `.pdf`).
- A video behind the image (a "motion photo") may not be found any more; there is
  a warning.

## Debian package notes
- `ar` is for Debian packages (`.deb`) and static libraries (`.a`). The other formats are
  in additional members called `_data`. Debian's rules say that programs have to ignore
  such names, and `dpkg` and `apt` do.
- A package begins with 132 fixed bytes. So TrueCrypt needs `--truecrypt-headers=backup`.
- A library works with the usual linkers, but `nm`, `ranlib` and LLVM's `lld` mention that `_data`
  is no object file, and `ar x` extracts it. Do not use it with `--whole-archive`.
  Libraries for macOS, BSD and Windows are not supported.
- The checksum of the package changes, so it does not fit into the index of an existing repository any more.

## gzip notes
- The other formats are in extra fields of the header, which have at most 64 KiB, so
  no *part* of them may be larger: an object of a PDF, a compressed file in a ZIP or ISO,
  the directory of a ZIP (about 800 files). The sum does not matter.
- For TrueCrypt and larger parts there is `--gzip-trailing`. It puts them behind the compressed
  data. `gzip` and `pigz` then decompress everything, but `gzip` warns about "trailing garbage". `tar xzf`
  and Python's `gzip` report an error.
- BusyBox reads only fields of up to 16 KiB. Polymixer keeps to that if all parts are small
  enough; otherwise BusyBox decompresses the content, but reports an error at the end.
- If possible, the content is in the first member of the file, for programs that only
  read one. `curl --compressed` does not accept files with several members at all.

## HTML and SVG notes
- The page is unchanged, and the other formats are in a `<noframes>` element behind it, which browsers
  skip. If one of them needs a place near the start (TrueCrypt with `--truecrypt-new-salt`, PDF), the
  output begins with such an element, and the page follows.
- The browser loads the whole file: 50 MB take one or two seconds, 400 MB about five, but much longer
  in Safari. On a web server, this is also what visitors download.
- The name has to end with `.html`. Pages in UTF-16 are not supported. If a page does not say which
  encoding it has, the output does.
- If the other data happens to contain `</noframes>`, e.g. in an uncompressed HTML file in a ZIP, browsers
  show what follows; there is a warning.
- SVG images are XML, which cannot contain binary data. But a compressed one (`.svgz`) works with
  the `gzip` module. Web servers have to send it with `Content-Encoding: gzip`.

## TIFF notes
- TIFF and BigTIFF with any compression, with several pages, tiles, reduced
  images, Exif and GPS data. Only the first 8 or 16 bytes have to be at the
  start, so it fits together with TrueCrypt (`--truecrypt-new-salt`).
- Classic TIFF cannot refer to anything behind 4 GiB. If the output gets that
  large, convert the image first: `tiffcp -8 in.tif out.tif`.
- Notes of the camera's maker (a part of the Exif data) may become unreadable;
  there is a warning. Raw images of cameras are therefore not a good source, and
  CR2 is refused.
- Data that no directory refers to is left out, with a warning if there is much
  of it, e.g. in large ImageJ stacks.

## Large files
Input files are mapped instead of loaded (all but PDF and PNG), and the output
is written piece by piece, so a container of many gigabytes needs little memory.
The output goes to a temporary file in the same directory first and replaces an
existing file only when it is complete. It may therefore have the same name as
an input.

## Shell notes
- Nothing changes for the script: `$0` is the output file, and arguments, standard input and the
  exit status work. So it can use the other formats in its own file:

  ```bash
  polymixer -o poly.sh -m shell zip pdf --shell-file=samples/sample.sh \
      --zip-file=samples/sample.zip --pdf-file=samples/sample.pdf
  bash poly.sh          # says what is in the file
  bash poly.sh list     # lists the files in the ZIP
  ```

- If there is room at the start of the file, the script stays there as it is. Otherwise only its first
  line does, and a jump to the rest follows. Both together have about 50 bytes, with
  `#!/usr/bin/env bash` about 60, so they fit into the salt of a TrueCrypt container (`--truecrypt-new-salt`).
- `--shell-jump` chooses how it jumps:

  | Value | Command | Remarks |
  |---|---|---|
  | `source` | `. <(tail ... \| head ...)` | for bash, but not version 3.2 of macOS; `${BASH_SOURCE[0]}` is not `$0` any more |
  | `eval` | `eval "$(tail ... \| head ...)"` | for every shell; `$?` is lost at a jump |
  | `pipe` | `tail ... \| head ... \| bash` | in a new shell, where `$0` is only `bash`; without arguments and input |
  | `auto` (default) | `source` for bash, otherwise `eval` | |

- If there are only small gaps between the other formats, e.g. in the bad blocks of a container, the
  script is divided between two commands. To find such places, Polymixer needs `bash`; without it, or
  if the gaps are too small, the whole script goes to the end of the file.
- In a divided script, `$!` changes at a jump, and there is an additional variable `__self`.

## Encrypted container notes
- A container has up to four headers, and each is enough to open a volume: the
  main header at the start, that of a hidden volume at 64 KiB, and a backup of
  both 128 and 64 KiB before the end of the file. Polymixer moves the backup headers
  to the end of the output. This makes the file up to 128 KiB longer.
- `--truecrypt-headers` and `--truecrypt-hidden-headers` choose which of them the
  output has:

  | Value | Effect |
  |---|---|
  | `auto` (default) | both; the backup header is left out, with a warning, if another format needs its place (e.g. a ZIP with about a thousand files or more) |
  | `both` | both, or an error |
  | `main` | only the main header |
  | `backup` | only the backup header; the place of the main header is free |
  | `none` | none, only for the hidden volume; it cannot be opened any more |

- `--truecrypt-headers=backup` is for formats that need more than the first 64
  bytes: `tar` and `sqlite` only work this way. It needs no password. Such a file opens
  with `veracrypt -m headerbak` or `cryptsetup --tcrypt-backup`. Do not append
  anything to it, and do not let VeraCrypt restore the main header.
- Without its password nobody can tell whether there is a hidden volume, so its
  headers are kept by default. `--truecrypt-no-hidden` leaves out its main header.
- With `--truecrypt-password`, the bad blocks of the filesystem inside the
  container (ext2/3/4, FAT, exFAT, NTFS) are read automatically and left free
  for other formats; `--truecrypt-badblocks-file` replaces that list.
- With `--truecrypt-hidden-password`, the same happens for the hidden volume, and
  the rest of it is protected. **Give both passwords if there is a hidden
  volume:** with the outer one alone, other formats may overwrite parts of it.
- All key derivations of TrueCrypt and VeraCrypt are tried, so a wrong password
  takes about ten seconds. Whirlpool and Streebog need `libgcrypt`, Argon2id needs
  the Python package `cryptography` 44 or later and up to 1 GiB of memory.
  AES is the only cipher.
- `--truecrypt-pim` and `--truecrypt-keyfiles` belong to the password, like in
  VeraCrypt. A container can have keyfiles and no password.
- Other users can see a password on the command line while Polymixer runs, and it
  stays in the history of the shell. `--truecrypt-password-file=FILE` reads it from
  a file, and with `-` Polymixer asks for it.
- The hidden volume has the same options, e.g. `--truecrypt-hidden-keyfiles`.
- `--truecrypt-make-room=200M` marks that much free space of the filesystem inside
  as bad, so the container needs no preparation. It changes only the output, where
  the volume has that much less free space from then on. `--truecrypt-hidden-make-room`
  does the same in the hidden volume. See also the filesystem notes.
- **This can overwrite a hidden volume**, which looks like free space to the
  outer filesystem. With `--truecrypt-hidden-password` its place is left alone;
  without it, Polymixer cannot know that there is one.
- Whoever has both the source and the output can see which sectors have changed.
- Foreign data can give a hidden volume away: whoever knows the outer password
  sees, for example, parts of a ZIP where only random bytes should be. Marking
  the same blocks as bad in the outer filesystem, too, explains them. It also
  keeps the outer filesystem from using them.
- Change the password *before* running Polymixer. VeraCrypt overwrites the whole 64 KiB
  around each header when it does that, and whatever other formats have there.
- Two outputs from the same container contain the same encrypted data, so they can
  be recognized as related, even with a new salt.
- Only containers with the layout of TrueCrypt 6 or later are supported.

## Filesystem notes
- `fs` reads the bad blocks of ext2/3/4, FAT12/16/32, exFAT and NTFS images from
  the image itself and leaves them free for other formats. Create such an image
  with `mkfs.ext2 -l LIST` or `mkfs.vfat -l LIST`.
- Or let Polymixer do it: `--fs-make-room=200M` marks free space as bad in the output,
  in all these filesystems. It prefers one piece, and does not move any files; if there are
  several pieces, every file of another format has to fit into one of them.
- `tools/mark_bad.py IMAGE BEGIN END` does this in a given place, e.g.
  `tools/mark_bad.py ntfs.img 20M 50M`. It changes the image, so work on a copy.
- The filesystem must have been unmounted cleanly. ext4 with `bigalloc` or `meta_bg`
  is not supported.
- Windows can undo this: `chkdsk /b` checks the bad clusters of NTFS again, and
  frees those that work. After that, files can overwrite the other formats.
- The image stays writable: filesystems never store anything in bad blocks, so
  the other formats survive even if the volume is filled completely.
- `--fs-badblocks-file` replaces that list, e.g. for other filesystems.
- Some places are free without bad blocks, because the filesystem does not use them:

  | Filesystem | Free | Larger with |
  |---|---|---|
  | ext2/3/4 | the first 1024 bytes, and behind the superblock the rest of the first block (with blocks larger than 2 KiB) | `mke2fs -b 65536`: 62 KiB |
  | FAT | the boot code in the boot sector (from byte 62, with FAT32 from 90), reserved sectors that contain only zeros | `mkfs.vfat -R 2048`: 1 MiB |
  | exFAT | the gap in front of the allocation table, and behind it | `mkfs.exfat -b 4M`: 4 MiB |

  So an ext2/3/4 image can also be a shell script, a PDF or a PNG, and a FAT image
  a PDF (its header goes into the boot code) and a ZIP, all without bad blocks.
  In a container, they are free as well (with `--truecrypt-password`).
- `--fs-boot-code` (or `--truecrypt-boot-code`) decides about the boot code. `auto`
  (default): free if it is empty or only says that this is no system disk, as
  after `mkfs.vfat`; `keep`: never; `free`: always, even if it starts a system.
  Where no other format needs the place, the code stays.

## Modules
A module is a file `<name>.py` or a package `<name>/` in a module directory;
its name is the file name. The bundled modules live in `polymixer/modules/`;
more directories can be added with `--module-path DIR` or `POLYMIXER_PATH`.
Entries starting with `_` are skipped. A module that needs several files is a
package: `pdf/` keeps its PDF reader in `pdf/parser.py`.

There are two kinds of modules:
- **Formats** contribute chunks to the output: `zip`, `pdf`, `truecrypt`
  (TrueCrypt and VeraCrypt headers, natively, AES-XTS), `fs` (images of
  ext2/3/4, FAT, exFAT, NTFS and other filesystems, using their bad blocks), `shell`, `wav` (wraps the
  foreign bytes in a `JUNK` chunk right after the RIFF header), `webp` and `avi` (similar), `mp3` (in the ID3 tag), `flac` (in a metadata block), `mp4` (the same
  with a `free` box after `ftyp`), `mkv` (MKV and WebM, with a `Void` element),
  `iso` (CD/DVD images; their files move to where there is room), `sqlite`
  (databases; the other formats are in free pages), `tar` (in members that the
  last file overwrites), `ar` (Debian packages and
  static libraries; in additional members), `elf` (programs; their segments may be anywhere), `zstd` (also LZ4;
  in skippable frames), `gzip` (in extra fields of the header), `html` (in a `<noframes>` element), `sevenzip` (7z archives), `tiff`, `jpeg` (in application segments of at most 64 KiB), `png` (wraps
  the foreign bytes in a private `prIv` chunk right after IHDR, sized exactly once
  every other module's chunk has a final position -- see "Sequential
  formats" below). A format whose own chunks are genuinely pinned to
  absolute byte 0 (`truecrypt` without `--truecrypt-new-salt`, which needs
  the whole 512-byte header there; `shell`, whose shebang must be the first
  bytes of the file) cannot share it with the start of a PNG, JPEG, WAV, WebP, AVI, MP3, FLAC, MP4, MKV, ar, gzip or HTML file; `--truecrypt-new-salt`
  only reserves bytes 0-63 as a hint, not a real chunk, so their start
  can sit there and the salt still works, whatever ends up in it.
- **Libraries** contribute no chunks, only functions other modules use:
  `badblocks`, `envelope`, `riff`.

`doc/writing-modules.md` is a step-by-step guide to writing your own module.

A module declares what it needs, and gets it handed over instead of importing
it:

```python
from polymixer.chunk import Chunk
from polymixer.module import Format

class Example(Format):
    """One-line description shown by `polymixer -l`."""
    requires = ("badblocks",)

    def options(self, opts):
        opts.add("file", required=True)              # --example-file
        self.deps.badblocks.add_options(opts)        # --example-badblocks-file ...

    def chunks(self):
        regions = self.deps.badblocks.usable_regions(...)
        ...
```

Only the modules selected with `-m` and their dependencies are loaded.
Missing modules, dependency cycles and modules that fail to import are
reported by name; `polymixer -l` lists everything, unavailable modules
included. A format that is only pulled in as a dependency lends its
functions but adds no chunks.

Chunks say where they may go:

```python
Chunk(data, at=0)                 # fixed; negative positions count from the end
Chunk(data, window=(0, 1024))     # anywhere in the window (for its start)
Chunk(data, window=(-65557, -22)) # window counted from the end, filled as late as possible
Chunk(data, window=(0, 1024), avoid=(1, 80))  # in the window, but not from 1 to 79
Chunk(data, after=header)         # anywhere behind another chunk
FillHint(at=0, size=64, filler="random")   # free bytes in this range get this filler
```

Flexible chunks are placed most constrained first, then largest first.

### Sequential formats

Most formats are *indexed*: a reader jumps to whatever offset it needs, so
foreign bytes anywhere in between are invisible to it. A few are
*sequential* (PNG, JPEG, WAV, WebP, AVI, MP3, FLAC, MP4, MKV, tar, ar, gzip, zstd, HTML): a
reader walks one block after another, and foreign bytes in between would
break it. Such a format implements `wrap(layout)` instead of fitting
everything into `chunks()`. The core places every module's `chunks()`
first; only once that is done, with every chunk (including other modules'
flexible ones) at a final position, does it call `wrap(layout)` on every
format, so a sequential format can read exactly where the foreign bytes it
needs to wrap begin and end and return new chunks -- an envelope, its own
remaining data -- at exact positions (`at=`) instead of guessing with
`window=`. `wrap`'s chunks are placed the same way as `chunks()`'s.

`claim(layout)` is for a format that needs the first choice: it runs before
the chunks that may be anywhere are placed, and returns chunks with `at=`.
JPEG and gzip use it, because they can skip only 64 KiB at once.

`wrap()` is not pinned to running exactly twice: a module calls
`layout.run_again()` from inside it to ask for another round, once its own
new chunks (and everything else's) have a position too. The core keeps
calling only the modules that asked, round after round, until a round
passes where nobody does -- any number of modules, any number of rounds,
including a module that only decides it needs a third round once it has
seen the result of its second. A run that never settles (a module always
asking for more) is reported by name instead of looping forever, the same
rule `layout.watch()` uses for a checksum that never stabilises.

A chunk another module placed with a negative `at=`/`window=` (counted from
the end of the file) is not resolved to its final position yet at this
point -- such chunks are meant to be found by jumping to an offset (a ZIP
central directory, a PDF trailer), so a sequential format can leave them
as trailing data after its own end marker, needing no envelope (almost no
reader looks past it anyway).

Once every chunk from every round is placed and the gaps are filled, each
format's
`finalize(layout)` runs. A chunk's data is read-only; `chunk.patch(offset,
data)` changes it. A format that computes over bytes it does not own watches
them: `layout.watch(begin, end, callback)` runs the callback once and again
whenever a patch changes bytes in that range, until nothing changes. So the
result does not depend on the order of `-m` (e.g. TrueCrypt re-encrypts its
header after the shell stub has landed in its salt). Reading foreign bytes
without watching them is an error. A format may also override
`placed(chunk, start, end)` (own chunks, or all with `observe_all = True`) and
`written(path)`.

## Architecture
The core is the `polymixer` package:
- `cli.py` — the command line (`polymixer`, `python -m polymixer`).
- `module.py` — the `Format` and `Library` base classes and prefixed options.
- `loader.py` — finding, importing and ordering modules by dependencies.
- `chunk.py` — `Chunk` (fixed, window, after) and `FillHint`.
- `layout.py` — placement, and the modules' view: positions, bytes, watches.
- `assembler.py` — the placement (one or more rounds, see "Sequential
  formats" above) → gap-fill → finalize pipeline.
- `files.py` — mapping inputs, writing the output.
- `fillers.py` — gap-filling strategies (`zero`, `random`).

The module system is still being reworked; see `doc/module-system.md` for the
design and `doc/status.md` for samples, known issues and open work.

## Tests and tools
```bash
python -m pytest -n auto     # in parallel; without -n one after another
```
The PDF tests also need `qpdf`, `pdftotext` (Poppler), `mutool` (MuPDF) and
`gs` (Ghostscript); without them they are skipped.

Sample inputs are under `samples/`; encrypted containers use the password
`test`. The scripts in `tools/` check a generated file with the usual
programs for each format, read-only and without root:

| Script | Checks with |
|---|---|
| `check-zip.sh FILE [-l]` | `zip -T`, `unzip -t` (`-l`: list the entries) |
| `check-pdf.sh FILE [TEXT] [PASSWORD]` | qpdf, Poppler, MuPDF and Ghostscript |
| `check-riff.sh FILE` | WAV, WebP, AVI: every chunk, FFmpeg |
| `check-png.sh FILE` | every chunk and its CRC, ImageMagick, FFmpeg, `pngcheck` if installed |
| `check-jpeg.sh FILE` | every segment, djpeg, ImageMagick, FFmpeg |
| `check-deb.sh FILE` | `dpkg` and `apt` in a container of Docker: install the package |
| `check-gzip.sh FILE` | every member, `gzip`, `pigz`, `busybox`, `bsdcat`, `zstd` |
| `check-sqlite.sh FILE` | `sqlite3`: integrity, number of pages and rows |
| `check-tiff.sh FILE` | `tiffinfo`: list the pages, decode all of them |
| `check-zstd.sh FILE` | `zstd` or `lz4`: decompress, list the frames |
| `check-tar.sh FILE` | `tar` and `bsdtar` (extract everything and compare) |
| `check-truecrypt.sh FILE [PASSWORD [OPTION...]]` | `cryptsetup tcryptDump`: which of the four headers open with this password (takes half a minute) |
| `check-elf.sh FILE` | `readelf` (does not start the program) |
| `check-audio.sh FILE` | MP3, FLAC: tags, FFmpeg decodes everything |
| `check-7z.sh FILE` | `7z` and `bsdtar`: test and list the archive |
| `check-iso.sh FILE` | xorriso and bsdtar (extract everything), list of boot entries |
| `check-fs.sh FILE` | ext2/3/4: `fsck.ext2 -n`, `debugfs` (lists the root directory); FAT: `fsck.vfat -n`; exFAT: `fsck.exfat -n`; NTFS: `ntfsfix -n` |

`tools/mark_bad.py` prepares images of filesystems (see "Filesystem notes").
`tools/make_sample_*.py` regenerate the files in `samples/`.

To look at a ZIP's structure byte by byte, use `zipdetails` (comes with Perl).

## License
MIT, see [`LICENSE`](LICENSE).

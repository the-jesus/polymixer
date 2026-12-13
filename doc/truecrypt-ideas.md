# Ideas for the truecrypt module

Status: 2026-12-13. Sections 1 to 3 are implemented, except for what is marked
there, and "Opening more containers" of section 4 except for the ciphers. The
rest is open. Other option names are proposals.
"Tested" means tried with `cryptsetup tcryptDump` 2.8.8 or VeraCrypt 1.26.31 on
generated containers; nothing was mounted, as that needs root.

## 1. What a container really needs

With `N` as the size of the **whole output file**, not of the container:

| Position | Size | Content |
|---|---|---|
| 0 | 512 | main header: 64 bytes of salt, 448 encrypted |
| 64 KiB | 512 | main header of the hidden volume |
| 128 KiB | | data; a hidden volume lies in the free space of the outer one |
| `N` - 128 KiB | 512 | backup header |
| `N` - 64 KiB | 512 | backup header of the hidden volume |

- Every header works alone. It has its own salt and contains the master key and
  the position and size of the data, counted from the start of the file.
- The rest of both header areas (about 127 KiB each) is random padding. Other
  formats may use it. Tested at the end; in front, the module does so already.
- Without the password, nobody can tell whether there is a hidden volume.
- The distance from the end has to be exact: with a backup header 512 bytes
  further on or back, cryptsetup does not open the file (tested). But the bytes
  behind each header are free, so the end of the file itself can belong to
  another format.
- Old containers (before TrueCrypt 6) have no backup headers, and the header of
  the hidden volume is 1536 bytes before the end. cryptsetup still looks there
  with `--tcrypt-hidden` (tested); VeraCrypt was not tried. The module does not
  know this layout. It could be one more place for a header.

### The problem until 2026-12-12: the backup headers were often lost

Readers look for the backup headers from the end of the file. The module keeps
them at their old distance from the *start*. As soon as another format makes
the output longer than the container, they are no longer found. Tested with
`sample.tc`:

| Output | Size | Backup header |
|---|---|---|
| container alone | 1048576 | found |
| with `sample.iso` | 1048576 | found |
| with `sample.pdf` | 1048861 | **lost** |
| with `sample.zip` | 1161568 | **lost** |

The main header still works, so nobody notices. But the statement about
`--truecrypt-no-hidden` (README and `--help`) that a hidden volume then opens
with its backup header is wrong for such files.

## 2. Choosing the headers

```
--truecrypt-headers=main|backup|both          (outer volume)
--truecrypt-hidden-headers=main|backup|both|none
```

| Value | Effect |
|---|---|
| `both` | both headers work; the backup moves to the new end of the file |
| `main` | the 512 bytes of the backup become free |
| `backup` | the 512 bytes of the main header become free |

Implemented with a fifth value, `auto`, as the default: like `both`, but a backup
header gives way to a format that needs its place. With `both`, a ZIP with about
a thousand files would be refused.
`--truecrypt-no-hidden` stays as it is; `none` drops the backup as well.

**What `backup` gains.** Bytes 0 to 64 KiB are free, instead of only 0 to 63
with `--truecrypt-new-salt`. No password is needed, and nothing is encrypted
again. A prototype built a file with each of the 15 other formats, and
`cryptsetup --tcrypt-backup` opened the container every time. New are:

- `tar` (needs bytes 0-511) and `sqlite` (needs more than 64); both are refused
  today, with and without a new salt. `tar` and `sqlite3` read the results.
- shell stubs, ELF program headers etc. of more than 64 bytes.

For the hidden volume, `backup` frees 512 bytes at 64 KiB. Little needs exactly
this place; the superblock of btrfs does.

**What it costs.**

- The user has to ask for the backup header: `veracrypt -m headerbak`,
  `cryptsetup --tcrypt-backup`, or the mount option in the GUI.
- It is the only header left. Anything appended to the file later makes the
  container unreadable.
- "Restore volume header" writes the main header back and destroys the other
  format.

**What has to change.**

- Place the two backup headers with `at=-131072` and `at=-65536`, 512 bytes
  each, instead of copying the whole area. The directory of a ZIP and the
  trailer of a PDF then fit into the padding behind them.
- The core needs a way to say "the file goes on up to here".
  `Layout.resolve_end_chunks()` ends the file with the last chunk, so without
  a ZIP or PDF at the end, the 65024 bytes behind the last header are missing,
  and both are at the wrong distance. The prototype used a chunk of one byte at
  `at=-1`, but that collides with a PDF. A `FillHint` with a negative position
  would be a clean solution.
- The size of the data has to come from the header, or be the size of the file
  minus 256 KiB. Today the backup area counts as data, so a bad block there
  would free a backup header.
- With `backup`, the password has to be tried on the backup header as well, in
  case the main header of the source is damaged already.

Later, `auto` could keep the main header only if nobody else needs its place.
For that, the core would need optional chunks that give way in a conflict.

## 3. The same for the hidden volume

```
--truecrypt-hidden-password=PASSWORD
--truecrypt-hidden-new-salt             (not implemented)
--truecrypt-hidden-badblocks-file=FILE  (not implemented)
```

The header of the hidden volume says where its data is, so
`DecryptedVolume` and `badblocks.from_image` work unchanged. A hidden volume can
have another key derivation than the outer one.

Which blocks are free depends on the passwords given. `O` and `H` are the bad
blocks of the outer and the hidden filesystem, as bytes of the file; `R` is the
range of the hidden volume:

| Passwords | Free for other formats |
|---|---|
| none | nothing |
| outer | `O`; damages a hidden volume that covers these blocks |
| hidden | `H` |
| both | (`O` outside `R`) and `H` |

With both passwords, the module knows `R` and the danger is gone. With the outer
one only, it should print a warning as soon as it frees blocks, because it
cannot know whether there is a hidden volume.

Things to keep in mind:

- The outer filesystem does not know about `H`: to it, these blocks are just
  free. Writing to the outer volume can destroy the foreign data, like
  the hidden volume itself. VeraCrypt's hidden volume protection helps, or
  marking the same blocks as bad in the outer filesystem, too.
- **Foreign data can give the hidden volume away.** Whoever knows the outer
  password sees a ZIP in a place that should be random free space. Marking the
  blocks as bad in the outer filesystem explains that better. The README should
  say this clearly.
- A new salt at 64 KiB is easy, but of little use: the 64 bytes are in a place
  that no format so far needs.

## 4. More ideas

### Independent volumes in one file

The four headers do not have to describe the same volume. Tested: a file with
four headers, four passwords and four separate data areas; cryptsetup reports
the right position for each. VeraCrypt accepts the two main headers; the backup
headers could not be tested without mounting.

The most useful variant has two containers: one in the normal header, one in the
"hidden" header, next to each other instead of inside each other. They cannot
damage each other, and both stay writable. This is *not* deniable, as the second
one does not lie in the free space of the first.

### Moving the data

The header contains the position of the data, and readers accept others than
128 KiB (tested as above). With the password, a container could begin at 10 MiB,
leaving one large gap in front without any bad blocks. The sector number is part
of the encryption, so all data has to be encrypted again. The same step could
choose a new master key (see "Linkable files" below).

Today, if the data does not begin at 128 KiB, the module silently ignores the
bad blocks inside. It should at least say so.

### Making room without preparing the container

- **Mark blocks as bad inside the container.** `tools/mark_bad.py` does this for
  plain exFAT and NTFS images. With the password, it could work on a container,
  encrypting the changed sectors again. ext2/3/4 and FAT would have to be
  added. The volume stays writable.
- **Use free blocks without marking them.** Simpler, but the volume must then
  only be mounted read-only. Needs an explicit option.

### Creating containers

`--truecrypt-create=fs.img` could build a container from a filesystem image, with
a matching layout from the start, optionally with a hidden volume.
`tools/make_sample_containers.py` already contains the basics, but derives its
keys from fixed labels. Real containers need `os.urandom`.

### Opening more containers

Needed as soon as a password is used:

- **Done.** All key derivations of TrueCrypt and VeraCrypt. With Argon2id, the
  length of the key (192 bytes) is part of the computation.
- **Done.** PIM and keyfiles.
- Twofish, Serpent, Camellia, Kuznyechik and cascades (see `doc/status.md`).
- **Done.** Passwords from a file or a prompt: on the command line, they are visible in
  the process list and the shell history.

### More control and checks

- `tools/check-truecrypt.sh` should try `--tcrypt-backup` and say which header
  opened. This would have shown the problem in section 1.
- After writing, the module could check all headers it knows the password for,
  and print how to open the file.
- A sample with a real hidden volume. The present test uses a copy of the outer
  header, so the data of a hidden volume is not tested.

### Not looked into

- System encryption keeps its header at byte 31744 (`--tcrypt-system`). This
  would leave even more room in front, but the rules for the data differ.
- LUKS2 also has two headers and could become a module of its own.

## 5. Dangers worth documenting

- **Changing the password with VeraCrypt destroys foreign data.** It fills the
  whole 64 KiB around the main and the backup header with new random bytes, not
  only the 512 bytes of the header (tested with `veracrypt -C`). Whatever another
  format stored there is gone. This is true today already. The password has to be
  changed *before* running polymixer.
- **Linkable files.** Two outputs from the same container contain the same
  encrypted data, even with a new salt, so they can be matched. Only a new master
  key helps.
- **Predictable salt.** With `--truecrypt-new-salt`, the other format determines
  the salt. If it is the same in many files, an attacker can compute keys for
  common passwords in advance. Bytes nobody claims are random, which helps as
  long as there are enough of them.

## 6. Proposed order

1. **Done.** Backup headers at the real end of the file, including the change to the core;
   extend `check-truecrypt.sh`. This fixes the problem in section 1.
2. **Done.** `--truecrypt-headers` and `--truecrypt-hidden-headers`. Small after step 1,
   and makes `tar` and `sqlite` possible.
3. **Done.** A sample with a real hidden volume, then `--truecrypt-hidden-password` with
   bad blocks from both filesystems.
4. **Done.** More key derivations, PIM, keyfiles, passwords from a file.
5. Marking bad blocks inside a container.
6. Moving the data, new master key, creating containers, independent volumes.
   These share most of their code.

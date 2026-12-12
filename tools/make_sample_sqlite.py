#!/usr/bin/env python3
"""Generate samples/sample.sqlite: a small database with 1024-byte pages.

It has what refers to pages in different ways: tables with and without rowid,
an index, values that need overflow pages, and free pages. Another SQLite
version may produce other bytes.
"""

import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    target = ROOT / "samples" / "sample.sqlite"
    target.unlink(missing_ok=True)
    db = sqlite3.connect(target)
    db.executescript("""
        PRAGMA page_size = 1024;
        CREATE TABLE dropped (x);
        CREATE TABLE squares (n INTEGER PRIMARY KEY, square INTEGER, text TEXT);
        CREATE INDEX by_text ON squares (text);
        CREATE TABLE words (word TEXT PRIMARY KEY, length INTEGER) WITHOUT ROWID;
        CREATE TABLE long (text TEXT);
        CREATE VIEW even AS SELECT * FROM squares WHERE n % 2 = 0;
    """)
    db.executemany("INSERT INTO dropped VALUES (?)", [("deleted " * 100,)] * 10)
    db.executemany("INSERT INTO squares VALUES (?, ?, ?)", [(n, n * n, f"the square of {n}") for n in range(300)])
    db.executemany("INSERT INTO words VALUES (?, ?)",
                   [(word, len(word)) for word in ("poly", "mixer", "zip", "pdf", "sqlite")])
    db.executemany("INSERT INTO long VALUES (?)", [(f"{n} " * 1500,) for n in range(3)])
    db.execute("DROP TABLE dropped")
    db.commit()
    db.close()
    print(f"samples/sample.sqlite: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()

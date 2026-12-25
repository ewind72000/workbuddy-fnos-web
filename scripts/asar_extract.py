#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal, dependency-free Electron asar extractor (read-only on the input).

Only what the builder needs: read the Chromium Pickle header, then write every
regular file to <out>/<path>.  Entries flagged "unpacked" are skipped because
their payload lives in the sibling <name>.unpacked/ directory (the builder copies
that directory separately).  Symlink entries are recreated as relative symlinks.

Usage: python3 asar_extract.py <app.asar> <out-dir> [--list-unpacked]
Exit codes: 0 ok / 1 error
"""
from __future__ import annotations

import json
import os
import struct
import sys


def read_header(fh):
    head = fh.read(16)
    if len(head) < 16:
        raise ValueError("file too small to be an asar archive")
    _size_pickle_len, header_size = struct.unpack("<II", head[:8])
    if header_size < 8 or header_size > 256 * 1024 * 1024:
        raise ValueError(f"unexpected header size: {header_size}")
    fh.seek(8)
    hb = fh.read(header_size)
    if len(hb) != header_size:
        raise ValueError("truncated header")
    _payload_size, str_len = struct.unpack("<II", hb[:8])
    if str_len > header_size:
        raise ValueError("header string length out of range")
    header = json.loads(hb[8:8 + str_len].decode("utf-8"))
    return header, 8 + header_size


def walk(node, prefix, out, unpacked):
    for name, entry in (node.get("files") or {}).items():
        rel = f"{prefix}/{name}" if prefix else name
        if "files" in entry:
            walk(entry, rel, out, unpacked)
            continue
        if "link" in entry:
            out.append(("link", rel, entry["link"]))
            continue
        if entry.get("unpacked"):
            unpacked.append(rel)
            continue
        out.append(("file", rel, entry.get("size", 0), int(entry.get("offset", 0))))


def main(argv):
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    asar_path, out_dir = argv[1], argv[2]
    list_unpacked = "--list-unpacked" in argv[3:]

    with open(asar_path, "rb") as fh:
        header, data_offset = read_header(fh)
        entries, unpacked = [], []
        walk(header, "", entries, unpacked)

        files = [e for e in entries if e[0] == "file"]
        total = sum(e[2] for e in files)
        print(f"asar: {asar_path}")
        print(f"header bytes={data_offset} entries={len(entries)} files={len(files)} "
              f"links={len(entries) - len(files)} unpacked={len(unpacked)} payload={total}")
        if list_unpacked:
            for rel in unpacked:
                print("UNPACKED", rel)

        os.makedirs(out_dir, exist_ok=True)
        written = 0
        for kind, rel, *rest in entries:
            dst = os.path.join(out_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if kind == "link":
                if os.path.lexists(dst):
                    os.remove(dst)
                os.symlink(rest[0], dst)
                continue
            size, offset = rest
            fh.seek(data_offset + offset)
            with open(dst, "wb") as out:
                left = size
                while left > 0:
                    chunk = fh.read(min(left, 1024 * 1024))
                    if not chunk:
                        raise ValueError(f"unexpected EOF while writing {rel}")
                    out.write(chunk)
                    left -= len(chunk)
            written += 1
    print(f"extracted {written} files -> {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

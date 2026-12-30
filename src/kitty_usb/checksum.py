# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""SHA-256 checks for ISO images."""

import hashlib
import os
import re
from dataclasses import dataclass, field

from kitty_usb.image import ImageError, image_name, image_path, image_size, open_image

CHUNK = 4 * 1024 * 1024
HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
GNU_RE = re.compile(r"^([0-9a-fA-F]{64})\s+[* ]?(.+?)\s*$")
BSD_RE = re.compile(r"^SHA256\s*\((.+)\)\s*=\s*([0-9a-fA-F]{64})\s*$")
# b001 (a = alpha, b = beta, r = release), or a build date like 2026.12.17 for the first releases
KITTY_VERSION = r"[abr][0-9]{3}|[0-9]{4}\.[0-9]{2}\.[0-9]{2}"
# kittylinux-b001-x86_64.iso, or with an edition: kittylinux-b001-deck-x86_64.iso
KITTY_ISO_RE = re.compile(rf"^kittylinux-({KITTY_VERSION})(?:-([a-z][a-z0-9]*(?:-[a-z0-9]+)*))?-x86_64\.iso\Z")


class ChecksumError(Exception):
    pass


class Cancelled(Exception):
    pass


def parse_checksums(text):
    """[(hex, filename or None)] from a .sha256 / SHA256SUMS file (GNU, BSD or bare hex)."""
    entries = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        if HEX_RE.match(line):
            entries.append((line.lower(), None))
        elif m := GNU_RE.match(line):
            entries.append((m.group(1).lower(), m.group(2).lstrip("*")))
        elif m := BSD_RE.match(line):
            entries.append((m.group(2).lower(), m.group(1)))
    return entries


def expected_for(text, filename):
    """The checksum for `filename` in a checksum file's text.

    A file with a single entry is accepted whatever name it lists; with several,
    the entry must name the file.
    """
    entries = parse_checksums(text)
    if not entries:
        raise ChecksumError("No SHA-256 checksum found in the checksum file.")
    base = os.path.basename(filename) if filename else None
    named = [h for h, name in entries if name and base and os.path.basename(name) == base]
    if named:
        return named[0]
    if len(entries) == 1:
        return entries[0][0]
    raise ChecksumError(f"The checksum file has no line for {base}.")


def sha256_file(path, progress=None, cancel=None):
    """Hex SHA-256 of a file. progress(done, total) is called as it goes; cancel is a threading.Event."""
    total = image_size(path)
    h = hashlib.sha256()
    done = 0
    with open_image(path) as f:
        while chunk := f.read(CHUNK):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return h.hexdigest()


def find_checksum_file(iso_path):
    """A checksum file next to the ISO: image.iso.sha256, image.sha256, SHA256SUMS or sha256sums.txt."""
    iso_path = image_path(iso_path)
    base = os.path.basename(iso_path)
    folder = os.path.dirname(os.path.abspath(iso_path))
    stem = base[:-4] if base.lower().endswith(".iso") else base
    for name in (base + ".sha256", base + ".sha256sum", stem + ".sha256", "SHA256SUMS", "sha256sums.txt"):
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate):
            try:
                with open(candidate, encoding="utf-8", errors="replace") as f:
                    expected_for(f.read(), base)
                return candidate
            except ChecksumError:
                continue
    return None


def kittylinux_tag(iso_path):
    """The release tag (iso-b001 or iso-YYYY.MM.DD) for an official KittyLinux ISO name, else None."""
    m = KITTY_ISO_RE.match(image_name(iso_path))
    return f"iso-{m.group(1)}" if m else None


@dataclass
class VerifyResult:
    path: str
    actual: str = ""
    expected: list = field(default_factory=list)  # [(source description, hex)]
    notes: list = field(default_factory=list)  # things that could not be checked
    kittylinux_tag: str = ""

    @property
    def mismatches(self):
        return [(src, hexv) for src, hexv in self.expected if hexv != self.actual]

    @property
    def status(self):
        """ok: matched every known checksum; mismatch: any differs; unknown: nothing to compare with."""
        if self.mismatches:
            return "mismatch"
        return "ok" if self.expected else "unknown"

    @property
    def ok(self):
        return self.status == "ok"

    def to_json(self):
        return {
            "path": self.path, "sha256": self.actual, "status": self.status,
            "kittylinux_release": self.kittylinux_tag or None,
            "checked_against": [{"source": s, "sha256": h, "match": h == self.actual} for s, h in self.expected],
            "notes": self.notes,
        }


def verify_image(path, checksum=None, check_release=True, fetch_release=None, progress=None, cancel=None):
    """Hashes an ISO and compares it with every checksum we can find.

    checksum: a checksum file path or a 64-character hex string; by default a
    .sha256 file next to the ISO is used. For a KittyLinux ISO the checksum
    published with its GitHub release is checked too (fetch_release(tag, iso_name) → hex).
    """
    if not os.path.isfile(path):
        raise ChecksumError(f"{path} is not a file.")
    try:
        image_size(path)
    except ImageError as err:
        raise ChecksumError(str(err)) from err
    result = VerifyResult(path=os.path.abspath(path))
    name = image_name(path)

    if checksum and HEX_RE.match(checksum.strip()):
        result.expected.append(("the checksum you gave", checksum.strip().lower()))
    else:
        sumfile = checksum or find_checksum_file(path)
        if sumfile:
            try:
                with open(sumfile, encoding="utf-8", errors="replace") as f:
                    result.expected.append((sumfile, expected_for(f.read(), name)))
            except OSError as err:
                raise ChecksumError(f"Can't read {sumfile}: {err.strerror}") from err
        else:
            result.notes.append("No .sha256 file next to the image.")

    tag = kittylinux_tag(path)
    if tag:
        result.kittylinux_tag = tag
        if check_release:
            if fetch_release is None:
                from kitty_usb.releases import fetch_release_checksum as fetch_release
            try:
                result.expected.append((f"KittyLinux release {tag}", fetch_release(tag, name)))
            except Exception as err:  # offline, rate-limited, release gone: say so, don't fail
                result.notes.append(f"Couldn't get the checksum from release {tag}: {err}")

    result.actual = sha256_file(path, progress, cancel)
    return result

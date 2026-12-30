# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Image files, whole or in parts.

A big ISO can come as NAME.iso.001, NAME.iso.002, ... It is named by its first part and
read as one file, so it never has to be joined on the disk first.
"""

import io
import os
import re

PART_RE = re.compile(r"(.+\.(?:iso|img))\.([0-9]{3})", re.IGNORECASE)


class ImageError(Exception):
    pass


def image_path(path):
    """The path the whole image has or would have: x.iso for x.iso and for x.iso.001."""
    path = os.fspath(path)
    m = PART_RE.fullmatch(path)
    return m.group(1) if m else path


def image_name(path):
    return os.path.basename(image_path(path))


def image_files(path):
    """[path], or every part in order when path is the first part. ImageError when one is missing."""
    path = os.fspath(path)
    m = PART_RE.fullmatch(path)
    if not m:
        return [path]
    whole, name = m.group(1), os.path.basename(m.group(1))
    if m.group(2) != "001":
        raise ImageError(f"This is part {m.group(2)} of {name}. Choose the first part, {name}.001.")
    try:
        found = {int(p.group(2)) for e in os.listdir(os.path.dirname(whole) or ".")
                 if (p := PART_RE.fullmatch(e)) and p.group(1) == name}
    except OSError as err:
        raise ImageError(f"Can't read the folder of {name}: {err.strerror}") from err
    if 1 not in found:
        raise ImageError(f"{path} is not a file.")
    missing = sorted(set(range(1, max(found) + 1)) - found)
    if missing:
        raise ImageError(f"A part is missing: {', '.join(f'{name}.{n:03d}' for n in missing)}. "
                         "Put all the parts in one folder.")
    files = [f"{whole}.{n:03d}" for n in range(1, max(found) + 1)]
    if sum(map(os.path.getsize, files)) < _size_in_header(files[0]):
        raise ImageError(f"{name} isn't complete. Its last part is missing or cut short "
                         f"(there are {len(files)} parts here).")
    return files


def _size_in_header(path):
    """How big an ISO says it is, or 0 when the file isn't an ISO."""
    with open(path, "rb") as f:
        f.seek(16 * 2048)
        header = f.read(2048)
    if header[:6] != b"\x01CD001" or len(header) < 84:
        return 0
    return int.from_bytes(header[80:84], "little") * 2048


def image_size(path):
    return sum(map(os.path.getsize, image_files(path)))


def image_key(path):
    """Changes when the image changes."""
    return tuple((p, st.st_size, st.st_mtime_ns) for p in image_files(path) for st in [os.stat(p)])


class _Parts(io.RawIOBase):
    """Reads several files one after the other."""

    def __init__(self, files):
        self.files = list(files)
        self.current = None

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            if self.current is None:
                if not self.files:
                    return 0
                self.current = open(self.files.pop(0), "rb", buffering=0)
            n = self.current.readinto(buffer)
            if n:
                return n
            self.current.close()
            self.current = None

    def close(self):
        if self.current is not None:
            self.current.close()
            self.current = None
        super().close()


def open_image(path):
    """The whole image for reading, from its first byte to its last."""
    files = image_files(path)
    if len(files) == 1:
        return open(files[0], "rb")
    return io.BufferedReader(_Parts(files), 1024 * 1024)

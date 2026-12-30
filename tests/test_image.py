# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import hashlib
import os

import pytest

from kitty_usb import image as im
from kitty_usb.checksum import ChecksumError, kittylinux_tag, sha256_file, verify_image
from kitty_usb.releases import local_isos

DATA = os.urandom(100_000)
SHA = hashlib.sha256(DATA).hexdigest()


def split(folder, data=DATA, size=40_000, name="kittylinux-b002-xfce-x86_64.iso"):
    files = []
    for n, start in enumerate(range(0, len(data), size), 1):
        files.append(folder / f"{name}.{n:03d}")
        files[-1].write_bytes(data[start:start + size])
    return files


def test_parts_are_read_as_one_file(tmp_path):
    first = str(split(tmp_path)[0])
    assert im.image_size(first) == len(DATA) and im.image_name(first) == "kittylinux-b002-xfce-x86_64.iso"
    with im.open_image(first) as f:
        assert f.read(50_000) == DATA[:50_000] and f.read() == DATA[50_000:] and f.read(5) == b""
    assert sha256_file(first) == SHA
    assert kittylinux_tag(first) == "iso-b002"


def test_a_whole_image_is_just_itself(tmp_path):
    whole = tmp_path / "x.iso"
    whole.write_bytes(DATA)
    assert im.image_files(whole) == [str(whole)] and im.open_image(whole).read() == DATA


def test_verify_parts(tmp_path):
    first = str(split(tmp_path)[0])
    name = im.image_name(first)
    (tmp_path / f"{name}.sha256").write_text(f"{SHA}  {name}\n")
    asked = []
    assert verify_image(first, fetch_release=lambda *a: asked.append(a) or SHA).ok
    assert asked == [("iso-b002", name)]


def test_missing_parts(tmp_path):
    files = split(tmp_path, size=20_000)
    os.remove(files[1])
    os.remove(files[3])
    with pytest.raises(im.ImageError, match=r"missing: .*\.iso\.002, .*\.iso\.004\."):
        im.image_files(str(files[0]))
    with pytest.raises(ChecksumError, match="missing"):
        verify_image(str(files[0]), check_release=False)
    with pytest.raises(im.ImageError, match=r"part 003 .* Choose the first part, .*\.001"):
        im.image_files(str(files[2]))
    assert local_isos([str(tmp_path)]) == []


def test_a_missing_last_part_is_noticed_from_the_iso_header(tmp_path):
    data = bytearray(100_000)
    data[32768:32774] = b"\x01CD001"
    data[32768 + 80:32768 + 84] = (48).to_bytes(4, "little")  # 48 blocks of 2048 bytes
    files = split(tmp_path, bytes(data))
    assert im.image_size(str(files[0])) == 100_000
    assert local_isos([str(tmp_path)]) == [(str(files[0]), 100_000)]
    os.remove(files[2])
    with pytest.raises(im.ImageError, match="isn't complete"):
        im.image_size(str(files[0]))

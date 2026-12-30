# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Formatting against the fake udisks2. No real disk is ever opened."""

import os
import threading

import pytest
from conftest import MOUNTINFO, SWAPS
from fakes import B, FakeClient, typical_machine

from kitty_usb import format as fmt
from kitty_usb.checksum import Cancelled
from kitty_usb.drives import find_drive
from kitty_usb.flash import FlashError
from kitty_usb.format import FILESYSTEMS, FormatError, clean_label, default_filesystem, format_drive

FAT32, EXFAT, EXT4 = (FILESYSTEMS[k] for k in ("fat32", "exfat", "ext4"))
CHANGES = ("open_for_restore", "new_partition_table", "new_partition")
DRIVES = "/org/freedesktop/UDisks2/drives/"
BLOCK = "org.freedesktop.UDisks2.Block"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(fmt.time, "sleep", lambda s: None)


@pytest.fixture
def env(tmp_path, sysfs):
    stick = tmp_path / "fake-sdb"
    stick.write_bytes(b"")
    client = FakeClient(typical_machine(), {B + "sdb": str(stick)})
    return client, stick, {"mountinfo": MOUNTINFO, "swaps": SWAPS, "sysfs": sysfs}


def changes(client):
    return [c for c in client.calls if c[0] in CHANGES]


@pytest.mark.parametrize(("fs", "mbr", "label", "written"), [
    (FAT32, "0x0c", "kitty", "KITTY"), (EXFAT, "0x07", "Kitty", "Kitty"), (EXT4, "0x83", "", "")])
def test_quick_format(env, fs, mbr, label, written):
    client, stick, kw = env
    result = format_drive(client, find_drive(client, "/dev/sdb", **kw), fs, label, **kw)
    assert (result.device, result.filesystem, result.label) == ("/dev/sdb1", fs.name, written)
    assert changes(client) == [("new_partition_table", B + "sdb", "dos"),
                               ("new_partition", B + "sdb", 1024 * 1024, mbr, fs.udisks, written)]
    names = [c[0] for c in client.calls]
    assert names.index("unmount") < names.index("new_partition_table")
    assert "power_off" not in names and stick.read_bytes() == b""


def set_size(client, size):
    client.objs[DRIVES + "stick"]["org.freedesktop.UDisks2.Drive"]["Size"] = size
    client.objs[B + "sdb"][BLOCK]["Size"] = size


def test_full_format_overwrites_everything_first(env):
    client, stick, kw = env
    size = 20 * 1024 * 1024 + 512
    set_size(client, size)
    stick.write_bytes(os.urandom(size))
    seen = []
    format_drive(client, find_drive(client, "/dev/sdb", **kw), FAT32, quick=False,
                 progress=lambda *a: seen.append(a), **kw)
    assert stick.read_bytes() == bytes(size)
    assert [c[0] for c in changes(client)] == list(CHANGES)
    assert ("erase", size, size) in seen


def test_drives_over_2_tib_get_gpt(env):
    client, _stick, kw = env
    set_size(client, 4_000_000_000_000)
    drive = find_drive(client, "/dev/sdb", **kw)
    with pytest.raises(FormatError, match="2 TB"):
        format_drive(client, drive, FAT32, **kw)
    assert changes(client) == []
    format_drive(client, drive, EXFAT, **kw)
    assert changes(client)[0][2] == "gpt" and changes(client)[1][3] == fmt.GPT_DATA


@pytest.mark.parametrize("device", ["/dev/nvme0n1", "/dev/sda", "/dev/sdd"])
def test_refused_drives_are_never_touched(env, device):
    client, _stick, kw = env
    with pytest.raises(FlashError, match="can't be used"):
        format_drive(client, find_drive(client, device, **kw), FAT32, **kw)
    assert changes(client) == []


def test_the_system_disk_is_refused_even_with_allow_fixed(env):
    client, _stick, kw = env
    drive = find_drive(client, "/dev/nvme0n1", allow_fixed=True, **kw)
    with pytest.raises(FlashError, match="running system"):
        format_drive(client, drive, FAT32, allow_fixed=True, **kw)
    assert changes(client) == []


def test_a_swapped_drive_is_refused(env):
    client, _stick, kw = env
    drive = find_drive(client, "/dev/sdb", **kw)
    client.objs[DRIVES + "stick"]["org.freedesktop.UDisks2.Drive"]["Serial"] = "OTHER"
    with pytest.raises(FlashError, match="different drive"):
        format_drive(client, drive, FAT32, **kw)
    assert changes(client) == []


def test_a_drive_swapped_while_erasing_is_not_formatted(env):
    client, _stick, kw = env
    set_size(client, 17 * 1024 * 1024)
    drive = find_drive(client, "/dev/sdb", **kw)

    def swap(phase, *_a):
        if phase == "erase":
            client.objs[DRIVES + "stick"]["org.freedesktop.UDisks2.Drive"]["Serial"] = "OTHER"
    with pytest.raises(FlashError, match="different drive"):
        format_drive(client, drive, FAT32, quick=False, progress=swap, **kw)
    assert [c[0] for c in changes(client)] == ["open_for_restore"]


@pytest.mark.parametrize("quick", [True, False])
def test_cancel(env, quick):
    client, stick, kw = env
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        format_drive(client, find_drive(client, "/dev/sdb", **kw), FAT32, quick=quick, cancel=stop, **kw)
    assert stick.read_bytes() == b"" and not [c for c in changes(client) if c[0].startswith("new_")]


def test_missing_tools(env):
    client, _stick, kw = env
    client.tools = {"ext4"}
    assert fmt.available_filesystems(client) == [EXT4]
    assert fmt.pick_filesystem(client, None, 16_000_000_000) is EXT4
    with pytest.raises(FormatError, match="aren't installed"):
        fmt.pick_filesystem(client, "exfat", 16_000_000_000)
    with pytest.raises(FormatError, match="aren't installed"):
        format_drive(client, find_drive(client, "/dev/sdb", **kw), FAT32, **kw)
    assert changes(client) == []
    client.tools = set()
    with pytest.raises(FormatError, match="No formatting tools"):
        fmt.pick_filesystem(client, None, 16_000_000_000)


def test_a_filesystem_that_never_shows_up_is_an_error(env):
    client, _stick, kw = env
    real = client.new_partition

    def silent(*args):
        path = real(*args)
        client.objs[path][BLOCK]["IdType"] = ""
        return path
    client.new_partition = silent
    with pytest.raises(FormatError, match="can't be found"):
        format_drive(client, find_drive(client, "/dev/sdb", **kw), FAT32, **kw)


def test_default_filesystem():
    everything = list(FILESYSTEMS.values())
    assert default_filesystem(everything, 32_000_000_000) is FAT32
    assert default_filesystem(everything, 64_000_000_000) is EXFAT
    assert default_filesystem([], 1) is None


def test_labels():
    assert clean_label(FAT32, " my stick ") == "MY STICK"
    assert clean_label(EXFAT, "Katė") == "Katė"
    assert clean_label(EXT4, None) == ""
    for fs, label in ((FAT32, "TWELVE CHARS"), (FAT32, "A/B"), (FAT32, "KATĖ"), (EXFAT, "x" * 16),
                      (EXT4, "ė" * 9), (EXT4, "a\nb")):
        with pytest.raises(FormatError):
            clean_label(fs, label)

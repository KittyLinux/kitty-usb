# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Making a normal empty drive: a new partition table with one partition and a filesystem.

udisks2 does the work, so KittyUSB still never runs as root. The same checks as
for flashing run again right before anything is erased.
"""

import os
import time
from dataclasses import dataclass

from kitty_usb.checksum import Cancelled
from kitty_usb.flash import CHUNK, SYNC_EVERY, FlashError, recheck, unmount_all, write_all
from kitty_usb.udisks import IFACE_BLOCK
from kitty_usb.util import zstr

MIB = 1024 * 1024
TIB = 1024 ** 4
MIN_SIZE = 16 * MIB
GPT_DATA = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
GPT_LINUX = "0fc63daf-8483-4772-8e79-3d69d8477de4"
FAT_FORBIDDEN = '"*+,./:;<=>?[\\]|'


class FormatError(FlashError):
    pass


@dataclass(frozen=True)
class Filesystem:
    key: str        # what the command line takes
    name: str       # what people see
    udisks: str     # udisks2's name for it
    mbr_type: str
    gpt_type: str
    label_max: int
    hint: str


FILESYSTEMS = {f.key: f for f in (
    Filesystem("fat32", "FAT32", "vfat", "0x0c", GPT_DATA, 11, "works everywhere, files up to 4 GB"),
    Filesystem("exfat", "exFAT", "exfat", "0x07", GPT_DATA, 15, "Windows, macOS and Linux, big files"),
    Filesystem("ext4", "ext4", "ext4", "0x83", GPT_LINUX, 16, "Linux only"),
)}


@dataclass
class FormatResult:
    device: str     # the new partition, like /dev/sdb1
    filesystem: str
    label: str
    seconds: float


def available_filesystems(client):
    """The filesystems whose tools are installed, in the order they are offered."""
    return [fs for fs in FILESYSTEMS.values() if client.can_format(fs.udisks)]


def default_filesystem(available, size):
    """FAT32 for drives up to 32 GB, exFAT for bigger ones; else the first one there is."""
    keys = [fs.key for fs in available]
    wanted = "fat32" if size <= 34_000_000_000 else "exfat"
    if wanted in keys:
        return FILESYSTEMS[wanted]
    return available[0] if available else None


def clean_label(fs, label):
    """The label as it will be written, or FormatError when the filesystem can't have it."""
    label = (label or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in label):
        raise FormatError("The label can't have control characters.")
    if fs.key == "fat32":
        label = label.upper()
        bad = sorted({ch for ch in label if ch in FAT_FORBIDDEN or ord(ch) > 126})
        if bad:
            raise FormatError(f"A FAT32 label can't have: {' '.join(bad)}")
    # ext4 counts bytes, exFAT counts UTF-16 units
    length = len(label.encode("utf-16-le")) // 2 if fs.key == "exfat" else len(label.encode())
    if length > fs.label_max:
        raise FormatError(f"The label is too long: {fs.name} takes up to {fs.label_max} characters.")
    return label


def format_problems(drive, fs):
    """Problems that forbid formatting `drive` ([] when it's fine)."""
    problems = []
    if not drive.eligible:
        problems.append(f"{drive.describe()} can't be used: {drive.refusal}.")
    elif drive.size < MIN_SIZE:
        problems.append(f"{drive.describe()} is too small.")
    elif fs.key == "fat32" and drive.size > 2 * TIB:
        problems.append("FAT32 only works up to 2 TB. Choose exFAT.")
    return problems


def _erase(client, drive, progress, cancel):
    """Writes zeros over the whole drive."""
    fd = client.open_for_restore(drive.block_path)
    zeros = bytes(CHUNK)
    done = since_sync = 0
    try:
        while done < drive.size:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            n = min(CHUNK, drive.size - done)
            write_all(fd, zeros[:n])
            done += n
            since_sync += n
            if since_sync >= SYNC_EVERY:
                os.fdatasync(fd)
                since_sync = 0
            if progress:
                progress("erase", done, drive.size)
        os.fsync(fd)
    finally:
        os.close(fd)


def make_filesystem(client, block_path, size, fs, label):
    """New partition table, one partition, filesystem. Returns the partition's object path."""
    gpt = size > 2 * TIB
    client.new_partition_table(block_path, "gpt" if gpt else "dos")
    return client.new_partition(block_path, MIB, fs.gpt_type if gpt else fs.mbr_type, fs.udisks, label)


def _look_up(client, path, fs):
    """The new partition's device name, once udisks2 sees the filesystem on it."""
    for _ in range(20):
        block = client.managed_objects().get(path, {}).get(IFACE_BLOCK, {})
        if block.get("IdType") == fs.udisks:
            return zstr(block.get("PreferredDevice")) or zstr(block.get("Device"))
        time.sleep(0.25)
    raise FormatError("The drive was formatted, but the new filesystem can't be found on it. "
                      "Plug it in again; if it still doesn't show, the drive may be faulty.")


def format_drive(client, drive, fs, label="", quick=True, progress=None, cancel=None, **find_kwargs):
    """Unmount → (erase everything) → partition table → filesystem.

    progress(phase, done, total) with phase in prepare, erase, format.
    Raises FlashError, Cancelled or udisks.UDisksError.
    """
    started = time.monotonic()
    label = clean_label(fs, label)
    if progress:
        progress("prepare", 0, 1)
    if not client.can_format(fs.udisks):
        raise FormatError(f"The tools for {fs.name} aren't installed.")

    def check():
        current = recheck(client, drive, None, **find_kwargs)
        problems = format_problems(current, fs)
        if problems:
            raise FormatError(" ".join(problems))
        unmount_all(client, current)
        return current

    current = check()
    if not quick:
        _erase(client, current, progress, cancel)
        current = check()  # erasing takes long: make sure it's still the same drive
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if progress:
        progress("format", 0, 1)
    path = make_filesystem(client, current.block_path, current.size, fs, label)
    return FormatResult(_look_up(client, path, fs), fs.name, label, time.monotonic() - started)


def pick_filesystem(client, key, size):
    """The filesystem named `key`, or the default for this size when key is empty."""
    available = available_filesystems(client)
    if not available:
        raise FormatError("No formatting tools found. Install dosfstools, exfatprogs or e2fsprogs.")
    if not key:
        return default_filesystem(available, size)
    if key not in [fs.key for fs in available]:
        raise FormatError(f"The tools for {FILESYSTEMS[key].name} aren't installed. "
                          f"You can use: {', '.join(fs.key for fs in available)}.")
    return FILESYSTEMS[key]


def describe_format(fs, label, quick):
    text = f"{fs.name}" + (f", label {label}" if label else ", no label")
    return text + ("" if quick else ", with everything overwritten first")


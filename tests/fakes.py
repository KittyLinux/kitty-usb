# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""A fake udisks2: GetManagedObjects data plus a client whose "devices" are temp files.

Tests never touch a real disk: open_for_restore/open_for_backup return fds of
ordinary files in a pytest tmp_path.
"""

import os

D = "/org/freedesktop/UDisks2/drives/"
B = "/org/freedesktop/UDisks2/block_devices/"
BLOCK = "org.freedesktop.UDisks2.Block"
DRIVE = "org.freedesktop.UDisks2.Drive"
FS = "org.freedesktop.UDisks2.Filesystem"
PART = "org.freedesktop.UDisks2.Partition"
SWAP = "org.freedesktop.UDisks2.Swapspace"


def zbytes(s):
    return list(s.encode() + b"\0")


def drive(name, *, model="Model", vendor="", serial=None, size=16_000_000_000, bus="usb", removable=True,
          can_power_off=True, optical=False):
    return D + name, {DRIVE: {
        "Model": model, "Vendor": vendor, "Serial": serial or f"SER-{name}", "Size": size,
        "ConnectionBus": bus, "Removable": removable, "MediaRemovable": removable,
        "CanPowerOff": can_power_off, "Ejectable": removable, "Optical": optical,
        "MediaCompatibility": ["optical_cd"] if optical else [],
    }}


def block(dev, drive_name, *, size=16_000_000_000, read_only=False, partition=False, mounts=(), swap=False,
          backing="/"):
    ifaces = {BLOCK: {
        "Device": zbytes(f"/dev/{dev}"), "PreferredDevice": zbytes(f"/dev/{dev}"),
        "Drive": D + drive_name if drive_name else "/", "Size": size, "ReadOnly": read_only,
        "CryptoBackingDevice": backing,
    }}
    if partition:
        ifaces[PART] = {"Number": 1}
    if mounts is not None and (mounts or partition):
        ifaces[FS] = {"MountPoints": [zbytes(m) for m in mounts]}
    if swap:
        ifaces[SWAP] = {"Active": True}
    return B + dev, ifaces


def objects(*pairs):
    return dict(pairs)


def typical_machine():
    """An NVMe system disk, an internal SATA data disk, a USB stick, a USB SSD and a card reader without a card."""
    return objects(
        drive("nvme", model="Samsung SSD 980", bus="", removable=False, size=500_000_000_000),
        block("nvme0n1", "nvme", size=500_000_000_000),
        block("nvme0n1p1", "nvme", partition=True, mounts=["/boot"]),
        block("nvme0n1p2", "nvme", partition=True, mounts=["/", "/home"]),
        drive("sata", model="TOSHIBA HDD", bus="", removable=False, size=250_000_000_000),
        block("sda", "sata", size=250_000_000_000),
        block("sda1", "sata", partition=True, mounts=["/mnt/data"]),
        drive("stick", vendor="SanDisk", model="Cruzer Blade", size=16_000_000_000),
        block("sdb", "stick"),
        block("sdb1", "stick", partition=True, mounts=["/run/media/kitty/STICK"]),
        drive("usbssd", vendor="Samsung", model="Portable SSD T7", removable=False, size=1_000_000_000_000),
        block("sdc", "usbssd", size=1_000_000_000_000),
        drive("reader", model="Card Reader", size=0),
        block("sdd", "reader", size=0),
    )


class FakeClient:
    def __init__(self, objs, devices=None):
        self.objs = objs
        self.devices = devices or {}  # block object path → file path standing in for the device
        self.calls = []
        self.tools = {"vfat", "exfat", "ext4"}

    def managed_objects(self):
        self.calls.append(("managed_objects",))
        return self.objs

    def open_for_restore(self, block_path):
        self.calls.append(("open_for_restore", block_path))
        return os.open(self.devices[block_path], os.O_WRONLY)

    def open_for_backup(self, block_path):
        self.calls.append(("open_for_backup", block_path))
        return os.open(self.devices[block_path], os.O_RDONLY)

    def unmount(self, path):
        self.calls.append(("unmount", path))
        self.objs[path][FS]["MountPoints"] = []

    def rescan(self, path):
        self.calls.append(("rescan", path))

    def power_off(self, path):
        self.calls.append(("power_off", path))

    def eject(self, path):
        self.calls.append(("eject", path))

    def can_format(self, fs_type):
        return fs_type in self.tools

    def new_partition_table(self, path, table):
        self.calls.append(("new_partition_table", path, table))
        for part in [p for p in self.objs if p.startswith(path) and p != path]:
            del self.objs[part]

    def new_partition(self, path, offset, part_type, fs_type, label):
        self.calls.append(("new_partition", path, offset, part_type, fs_type, label))
        dev = path.rsplit("/", 1)[1]
        new, ifaces = block(f"{dev}1", self.objs[path][BLOCK]["Drive"].rsplit("/", 1)[1], partition=True)
        ifaces[BLOCK].update(IdType=fs_type, IdLabel=label)
        self.objs[new] = ifaces
        return new

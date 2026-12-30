# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Finding drives that are safe to write to.

The rule: only removable/USB drives are offered, and a disk that holds the
running system (/, /boot, /usr, /var, /home, active swap) is always refused,
whatever flags are given. Nothing is ever picked automatically.
"""

import os
from dataclasses import asdict, dataclass, field

from kitty_usb.udisks import (
    IFACE_BLOCK,
    IFACE_DRIVE,
    IFACE_FS,
    IFACE_PARTITION,
    IFACE_SWAP,
)
from kitty_usb.util import human_size, zstr

# The last four are where live systems (Arch, Fedora, Debian, Ubuntu) keep the USB stick they run from
SYSTEM_MOUNTS = ("/", "/boot", "/boot/efi", "/efi", "/usr", "/var", "/home",
                 "/run/archiso/bootmnt", "/run/initramfs/live", "/run/live/medium", "/cdrom")
SYSFS_BLOCK = "/sys/class/block"

REASON_SYSTEM = "holds your running system (/, /boot or swap)"
REASON_IMAGE = "holds the image file you want to write"
REASON_NO_MEDIA = "no media inserted"
REASON_READ_ONLY = "read-only"
REASON_OPTICAL = "CD/DVD drive"
REASON_FIXED = "not a removable USB drive"
REASON_NO_BLOCK = "no block device"


@dataclass
class Partition:
    block_path: str
    device: str
    mountpoints: list = field(default_factory=list)
    has_filesystem: bool = False
    swap_active: bool = False


@dataclass
class Drive:
    object_path: str
    block_path: str
    device: str
    vendor: str
    model: str
    serial: str
    size: int
    bus: str
    removable: bool
    read_only: bool = False
    can_power_off: bool = False
    ejectable: bool = False
    partitions: list = field(default_factory=list)
    system: bool = False
    refusal: str = ""

    @property
    def eligible(self):
        return not self.refusal

    @property
    def name(self):
        name = " ".join(p for p in (self.vendor, self.model) if p).strip()
        return name or "Unknown drive"

    @property
    def mountpoints(self):
        return [m for p in self.partitions for m in p.mountpoints]

    def describe(self):
        return f"{self.name} ({human_size(self.size)}, {self.device})"

    def identity(self):
        """What must not change between choosing a drive and writing to it."""
        return (self.object_path, self.device, self.serial, self.size)

    def to_json(self):
        data = asdict(self)
        data["name"] = self.name
        data["eligible"] = self.eligible
        data["size_human"] = human_size(self.size)
        return data


# ---- which disks hold the running system (from /proc and /sys, independent of udisks2)

def _top_disks(name, sysfs=SYSFS_BLOCK, _seen=None):
    """Kernel names of the whole disks under a block device (partition → disk, dm/md → slaves)."""
    _seen = _seen if _seen is not None else set()
    if not name or name in _seen:
        return set()
    _seen.add(name)
    path = os.path.join(sysfs, name)
    if not os.path.exists(path):
        return {name}
    slaves_dir = os.path.join(path, "slaves")
    slaves = os.listdir(slaves_dir) if os.path.isdir(slaves_dir) else []
    if slaves:
        disks = set()
        for slave in slaves:
            disks |= _top_disks(slave, sysfs, _seen)
        return disks
    if os.path.exists(os.path.join(path, "partition")):
        parent = os.path.basename(os.path.dirname(os.path.realpath(path)))
        return _top_disks(parent, sysfs, _seen)
    return {name}


def _dev_name(source):
    if not source.startswith("/dev/"):
        return None
    return os.path.basename(os.path.realpath(source))


def _parse_mountinfo(text):
    """[(mountpoint, source)] from /proc/self/mountinfo."""
    mounts = []
    for line in text.splitlines():
        left, _, right = line.partition(" - ")
        fields, rfields = left.split(), right.split()
        if len(fields) < 5 or len(rfields) < 2:
            continue
        mountpoint = fields[4].replace("\\040", " ")
        mounts.append((mountpoint, rfields[1]))
    return mounts


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def system_disks(mountinfo=None, swaps=None, sysfs=SYSFS_BLOCK):
    """Device paths (/dev/sda) of the disks holding /, /boot, /usr, /var, /home or active swap."""
    mountinfo = _read("/proc/self/mountinfo") if mountinfo is None else mountinfo
    swaps = _read("/proc/swaps") if swaps is None else swaps
    names = set()
    for mountpoint, source in _parse_mountinfo(mountinfo):
        if mountpoint in SYSTEM_MOUNTS:
            names |= _top_disks(_dev_name(source), sysfs)
    for line in swaps.splitlines()[1:]:
        parts = line.split()
        if parts:
            names |= _top_disks(_dev_name(parts[0]), sysfs)
    names.discard(None)
    return {f"/dev/{n}" for n in names if n}


def disks_holding(path, mountinfo=None, sysfs=SYSFS_BLOCK):
    """Device paths of the disks a file lives on (used so an ISO is never written onto its own drive)."""
    mountinfo = _read("/proc/self/mountinfo") if mountinfo is None else mountinfo
    real = os.path.realpath(path)
    best, best_source = "", None
    for mountpoint, source in _parse_mountinfo(mountinfo):
        inside = real == mountpoint or real.startswith(mountpoint.rstrip("/") + "/")
        if inside and len(mountpoint) >= len(best):
            best, best_source = mountpoint, source
    if not best_source:
        return set()
    return {f"/dev/{n}" for n in _top_disks(_dev_name(best_source), sysfs) if n}


# ---- udisks2 objects → Drive list

def _resolve_drive(block_path, blocks, _depth=0):
    """The Drive object a block device sits on, following LUKS cleartext devices to their backing device."""
    props = blocks.get(block_path, {}).get(IFACE_BLOCK, {})
    drive = props.get("Drive", "/")
    if drive != "/" or _depth > 8:
        return drive
    backing = props.get("CryptoBackingDevice", "/")
    if backing != "/":
        return _resolve_drive(backing, blocks, _depth + 1)
    return "/"


def parse_drives(objects, system=frozenset(), avoid=frozenset(), allow_fixed=False):
    """Builds Drive objects from udisks2 GetManagedObjects() output.

    system: device paths of disks that hold the running system (always refused).
    avoid:  device paths of disks to refuse for another reason (the disk the image is on).
    allow_fixed: also offer non-removable, non-USB disks (never system disks).
    """
    blocks = {p: i for p, i in objects.items() if IFACE_BLOCK in i}
    drives = {}
    optical = set()
    for path, ifaces in objects.items():
        if IFACE_DRIVE not in ifaces:
            continue
        d = ifaces[IFACE_DRIVE]
        drives[path] = Drive(
            object_path=path, block_path="", device="",
            vendor=str(d.get("Vendor", "")).strip(), model=str(d.get("Model", "")).strip(),
            serial=str(d.get("Serial", "")).strip(), size=int(d.get("Size", 0)),
            bus=str(d.get("ConnectionBus", "")),
            removable=bool(d.get("Removable") or d.get("MediaRemovable")),
            can_power_off=bool(d.get("CanPowerOff")), ejectable=bool(d.get("Ejectable")),
        )
        if d.get("Optical") or any(str(m).startswith("optical") for m in d.get("MediaCompatibility", [])):
            optical.add(path)

    system_drive_paths = set()
    for path, ifaces in blocks.items():
        b = ifaces[IFACE_BLOCK]
        drive_path = _resolve_drive(path, blocks)
        mounts = [zstr(m) for m in ifaces.get(IFACE_FS, {}).get("MountPoints", [])]
        swap = bool(ifaces.get(IFACE_SWAP, {}).get("Active"))
        if any(m in SYSTEM_MOUNTS for m in mounts) or swap:
            system_drive_paths.add(drive_path)
        drive = drives.get(drive_path)
        if drive is None:
            continue
        device = zstr(b.get("PreferredDevice")) or zstr(b.get("Device"))
        is_whole = (IFACE_PARTITION not in ifaces and b.get("Drive", "/") == drive_path
                    and b.get("CryptoBackingDevice", "/") == "/")
        if is_whole:
            drive.block_path, drive.device = path, device
            drive.read_only = bool(b.get("ReadOnly"))
            if not drive.size:
                drive.size = int(b.get("Size", 0))
        else:
            drive.partitions.append(Partition(path, device, mounts, IFACE_FS in ifaces, swap))

    result = []
    for drive in drives.values():
        drive.partitions.sort(key=lambda p: p.device)
        drive.system = drive.object_path in system_drive_paths or drive.device in system
        usb = drive.bus == "usb"
        if not drive.block_path:
            drive.refusal = REASON_NO_BLOCK
        elif drive.system:
            drive.refusal = REASON_SYSTEM
        elif drive.device in avoid:
            drive.refusal = REASON_IMAGE
        elif drive.object_path in optical:
            drive.refusal = REASON_OPTICAL
        elif not drive.size:
            drive.refusal = REASON_NO_MEDIA
        elif drive.read_only:
            drive.refusal = REASON_READ_ONLY
        elif not (usb or drive.removable) and not allow_fixed:
            drive.refusal = REASON_FIXED
        result.append(drive)
    result.sort(key=lambda d: (not d.eligible, d.device or d.object_path))
    return result


def list_drives(client, include_refused=False, allow_fixed=False, image=None, mountinfo=None, swaps=None,
                sysfs=SYSFS_BLOCK):
    """Drives udisks2 knows about; only the ones safe to write unless include_refused is set."""
    avoid = disks_holding(image, mountinfo, sysfs) if image else set()
    drives = parse_drives(client.managed_objects(), system_disks(mountinfo, swaps, sysfs), avoid, allow_fixed)
    return drives if include_refused else [d for d in drives if d.eligible]


class DriveNotFound(Exception):
    pass


def find_drive(client, device, **kwargs):
    """The drive whose whole-disk device is `device` (e.g. /dev/sdb), refused or not.

    Raises DriveNotFound when nothing matches, or when a partition (/dev/sdb1) was named:
    an ISO goes onto the whole drive, never into a partition.
    """
    real = os.path.realpath(device)
    for drive in list_drives(client, include_refused=True, **kwargs):
        if drive.device and (device == drive.device or real == os.path.realpath(drive.device)):
            return drive
        for part in drive.partitions:
            if part.device and (device == part.device or real == os.path.realpath(part.device)):
                raise DriveNotFound(
                    f"{device} is a partition of {drive.device}. Name the whole drive, like {drive.device}.")
    raise DriveNotFound(f"No drive {device} found. Run kitty-usb --list-drives to see the drives.")

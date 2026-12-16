# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

# Mount table and sysfs of the fake machine in fakes.typical_machine()
MOUNTINFO = """\
22 1 259:2 / / rw,relatime shared:1 - btrfs /dev/nvme0n1p2 rw
23 22 259:2 /@home /home rw,relatime shared:2 - btrfs /dev/nvme0n1p2 rw
24 22 259:1 / /boot rw,relatime shared:3 - vfat /dev/nvme0n1p1 rw
25 22 8:1 / /mnt/data rw,relatime shared:4 - ext4 /dev/sda1 rw
26 22 8:17 / /run/media/kitty/STICK rw,nosuid shared:5 - vfat /dev/sdb1 rw
27 22 0:5 / /proc rw - proc proc rw
"""
SWAPS = """Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority
/dev/zram0                              partition\t7000000\t\t0\t\t100
"""


def make_sysfs(root, disks):
    """A fake /sys/class/block: disks = {"sda": ["sda1"], "dm-0": {"slaves": ["sdb2"]}}."""
    devices = root / "devices"
    cls = root / "class_block"
    devices.mkdir(parents=True, exist_ok=True)
    cls.mkdir(parents=True, exist_ok=True)
    for disk, spec in disks.items():
        d = devices / disk
        d.mkdir(exist_ok=True)
        (cls / disk).symlink_to(d)
        if isinstance(spec, dict):
            (d / "slaves").mkdir()
            for slave in spec["slaves"]:
                (d / "slaves" / slave).touch()
            continue
        for part in spec:
            p = d / part
            p.mkdir()
            (p / "partition").write_text("1\n")
            (cls / part).symlink_to(p)
    return str(cls)


@pytest.fixture
def sysfs(tmp_path):
    return make_sysfs(tmp_path, {
        "nvme0n1": ["nvme0n1p1", "nvme0n1p2"], "sda": ["sda1"], "sdb": ["sdb1"], "sdc": [], "sdd": [],
        "zram0": [],
    })

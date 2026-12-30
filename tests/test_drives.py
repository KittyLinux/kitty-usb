# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import pytest
from conftest import MOUNTINFO, SWAPS, make_sysfs
from fakes import FakeClient, block, drive, objects, typical_machine

from kitty_usb import drives as d


def listed(client, sysfs, **kw):
    return d.list_drives(client, mountinfo=MOUNTINFO, swaps=SWAPS, sysfs=sysfs, **kw)


def test_only_usb_drives_with_media_are_offered(sysfs):
    found = listed(FakeClient(typical_machine()), sysfs)
    assert [x.device for x in found] == ["/dev/sdb", "/dev/sdc"]
    stick = found[0]
    assert stick.name == "SanDisk Cruzer Blade"
    assert stick.size == 16_000_000_000
    assert stick.mountpoints == ["/run/media/kitty/STICK"]
    assert stick.describe() == "SanDisk Cruzer Blade (16.0 GB, /dev/sdb)"


def test_refused_drives_say_why(sysfs):
    found = {x.device: x for x in listed(FakeClient(typical_machine()), sysfs, include_refused=True)}
    assert found["/dev/nvme0n1"].refusal == d.REASON_SYSTEM
    assert found["/dev/nvme0n1"].system
    assert found["/dev/sda"].refusal == d.REASON_FIXED
    assert found["/dev/sdd"].refusal == d.REASON_NO_MEDIA
    assert found["/dev/sdb"].eligible


def test_allow_fixed_never_allows_the_system_disk(sysfs):
    found = {x.device: x for x in listed(FakeClient(typical_machine()), sysfs, include_refused=True,
                                         allow_fixed=True)}
    assert found["/dev/sda"].eligible
    assert not found["/dev/nvme0n1"].eligible


def test_usb_disk_holding_root_is_refused_even_though_it_is_usb(tmp_path):
    # Live system booted from a USB stick: that stick holds / and must not be offered.
    objs = objects(drive("live"), block("sdb", "live"), block("sdb1", "live", partition=True, mounts=["/"]))
    sysfs = make_sysfs(tmp_path, {"sdb": ["sdb1"]})
    found = d.list_drives(FakeClient(objs), include_refused=True, mountinfo="", swaps="", sysfs=sysfs)
    assert found[0].refusal == d.REASON_SYSTEM


def test_active_swap_on_usb_drive_is_refused(tmp_path):
    objs = objects(drive("s"), block("sdb", "s"), block("sdb2", "s", partition=True, mounts=None, swap=True))
    found = d.parse_drives(objs)
    assert found[0].refusal == d.REASON_SYSTEM


def test_luks_root_is_traced_to_its_disk():
    # / lives on a LUKS cleartext device whose backing partition is on the USB disk
    objs = objects(
        drive("enc"), block("sdb", "enc"), block("sdb1", "enc", partition=True, mounts=None),
        block("dm-0", None, mounts=["/"], backing="/org/freedesktop/UDisks2/block_devices/sdb1"),
    )
    assert d.parse_drives(objs)[0].refusal == d.REASON_SYSTEM


def test_system_disks_from_proc_and_sys(tmp_path):
    sysfs = make_sysfs(tmp_path, {"nvme0n1": ["nvme0n1p1", "nvme0n1p2"], "sdb": ["sdb1"], "zram0": []})
    assert d.system_disks(MOUNTINFO, SWAPS, sysfs) == {"/dev/nvme0n1", "/dev/zram0"}


def test_system_disks_follow_device_mapper_slaves(tmp_path):
    sysfs = make_sysfs(tmp_path, {"sdb": ["sdb2"], "dm-0": {"slaves": ["sdb2"]}})
    mountinfo = "22 1 254:0 / / rw - ext4 /dev/dm-0 rw\n"
    assert d.system_disks(mountinfo, "", sysfs) == {"/dev/sdb"}


def test_sysfs_system_disk_is_refused_even_if_udisks_misses_the_mount(tmp_path):
    objs = objects(drive("x"), block("sdb", "x"))
    found = d.parse_drives(objs, system={"/dev/sdb"})
    assert found[0].refusal == d.REASON_SYSTEM


def test_drive_holding_the_image_is_refused(sysfs):
    found = {x.device: x for x in listed(FakeClient(typical_machine()), sysfs, include_refused=True,
                                         image="/run/media/kitty/STICK/kittylinux.iso")}
    assert found["/dev/sdb"].refusal == d.REASON_IMAGE


def test_disks_holding_picks_the_longest_mountpoint(sysfs):
    assert d.disks_holding("/run/media/kitty/STICK/a.iso", MOUNTINFO, sysfs) == {"/dev/sdb"}
    assert d.disks_holding("/home/kitty/a.iso", MOUNTINFO, sysfs) == {"/dev/nvme0n1"}


@pytest.mark.parametrize("kwargs,reason", [
    ({"read_only": True}, d.REASON_READ_ONLY),
])
def test_read_only_block_is_refused(kwargs, reason):
    objs = objects(drive("r"), block("sdb", "r", **kwargs))
    assert d.parse_drives(objs)[0].refusal == reason


def test_optical_drive_is_refused():
    objs = objects(drive("cd", optical=True), block("sr0", "cd"))
    assert d.parse_drives(objs)[0].refusal == d.REASON_OPTICAL


def test_drive_without_block_is_refused():
    objs = objects(drive("ghost"))
    assert d.parse_drives(objs)[0].refusal == d.REASON_NO_BLOCK


def test_find_drive_rejects_partitions_and_unknown_devices(sysfs):
    client = FakeClient(typical_machine())
    kw = {"mountinfo": MOUNTINFO, "swaps": SWAPS, "sysfs": sysfs}
    assert d.find_drive(client, "/dev/sdb", **kw).name == "SanDisk Cruzer Blade"
    with pytest.raises(d.DriveNotFound, match="partition of /dev/sdb"):
        d.find_drive(client, "/dev/sdb1", **kw)
    with pytest.raises(d.DriveNotFound, match="No drive"):
        d.find_drive(client, "/dev/sdz", **kw)


def test_find_drive_returns_refused_drives_so_callers_can_explain(sysfs):
    drive_ = d.find_drive(FakeClient(typical_machine()), "/dev/nvme0n1", mountinfo=MOUNTINFO, swaps=SWAPS,
                          sysfs=sysfs)
    assert not drive_.eligible


def test_json_is_serialisable(sysfs):
    import json

    data = json.loads(json.dumps([x.to_json() for x in listed(FakeClient(typical_machine()), sysfs)]))
    assert data[0]["device"] == "/dev/sdb" and data[0]["eligible"] is True and data[0]["size_human"] == "16.0 GB"


def test_the_live_usb_the_system_runs_from_is_refused(sysfs):
    live = MOUNTINFO.replace("/run/media/kitty/STICK", "/run/archiso/bootmnt")
    stick = d.find_drive(FakeClient(typical_machine()), "/dev/sdb", mountinfo=live, swaps=SWAPS, sysfs=sysfs,
                         allow_fixed=True)
    assert stick.refusal == d.REASON_SYSTEM

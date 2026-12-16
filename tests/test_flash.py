# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Flashing against fake devices (plain temp files). No real disk is ever opened."""

import os
import threading

import pytest
from conftest import MOUNTINFO, SWAPS
from fakes import FS, B, FakeClient, typical_machine

from kitty_usb import flash as f
from kitty_usb.checksum import Cancelled
from kitty_usb.drives import find_drive

IMAGE = os.urandom(3 * 1024 * 1024 + 123)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(f.time, "sleep", lambda s: None)


@pytest.fixture
def env(tmp_path, sysfs):
    image = tmp_path / "kitty.iso"
    image.write_bytes(IMAGE)
    stick = tmp_path / "fake-sdb"
    stick.write_bytes(b"\xff" * 1024)
    client = FakeClient(typical_machine(), {B + "sdb": str(stick), B + "sdc": str(tmp_path / "fake-sdc")})
    kw = {"mountinfo": MOUNTINFO, "swaps": SWAPS, "sysfs": sysfs}
    return client, str(image), stick, kw


def opened(client):
    return [c for c in client.calls if c[0].startswith("open_")]


def test_flash_writes_verifies_unmounts_and_powers_off(env):
    client, image, stick, kw = env
    drive = find_drive(client, "/dev/sdb", **kw)
    phases = []
    result = f.flash(client, drive, image, progress=lambda p, d, t: phases.append(p), **kw)
    assert stick.read_bytes()[:len(IMAGE)] == IMAGE
    assert result.verified and result.powered_off and result.bytes_written == len(IMAGE)
    names = [c[0] for c in client.calls]
    assert names.index("unmount") < names.index("open_for_restore") < names.index("open_for_backup")
    assert ("power_off", drive.object_path) in client.calls
    assert {"prepare", "write", "sync", "verify", "finish"} <= set(phases)


def test_verification_catches_a_bad_drive(env, tmp_path):
    client, image, stick, kw = env
    liar = tmp_path / "liar"
    liar.write_bytes(b"\0" * len(IMAGE))  # a fake drive that loses what it's given
    real_backup = client.open_for_backup
    client.open_for_backup = lambda path: (real_backup(path), os.open(liar, os.O_RDONLY))[1]
    with pytest.raises(f.FlashError, match="Verification failed"):
        f.flash(client, find_drive(client, "/dev/sdb", **kw), image, **kw)
    assert ("power_off", B) not in client.calls


def test_refused_drive_is_never_opened(env):
    client, image, _stick, kw = env
    for device in ("/dev/nvme0n1", "/dev/sda", "/dev/sdd"):
        drive = find_drive(client, device, **kw)
        with pytest.raises(f.FlashError, match="can't be used"):
            f.flash(client, drive, image, **kw)
    assert opened(client) == []


def test_allow_fixed_still_refuses_the_system_disk(env):
    client, image, _stick, kw = env
    drive = find_drive(client, "/dev/nvme0n1", allow_fixed=True, **kw)
    with pytest.raises(f.FlashError, match="running system"):
        f.flash(client, drive, image, allow_fixed=True, **kw)
    assert opened(client) == []


def test_swapped_drive_is_detected_before_writing(env):
    client, image, _stick, kw = env
    drive = find_drive(client, "/dev/sdb", **kw)
    # The stick is replaced by another one that got the same /dev/sdb name
    client.objs["/org/freedesktop/UDisks2/drives/stick"]["org.freedesktop.UDisks2.Drive"]["Serial"] = "OTHER"
    with pytest.raises(f.FlashError, match="different drive"):
        f.flash(client, drive, image, **kw)
    assert opened(client) == []


def test_unplugged_drive_is_detected_before_writing(env):
    client, image, _stick, kw = env
    drive = find_drive(client, "/dev/sdb", **kw)
    for path in [p for p in client.objs if p.endswith(("/stick", "/sdb", "/sdb1"))]:
        del client.objs[path]
    with pytest.raises(f.FlashError, match="is gone"):
        f.flash(client, drive, image, **kw)
    assert opened(client) == []


def test_image_on_the_target_drive_is_refused(env, tmp_path):
    client, _image, _stick, kw = env
    drive = find_drive(client, "/dev/sdb", **kw)
    on_stick = "/run/media/kitty/STICK/kitty.iso"
    with pytest.raises(f.FlashError, match="holds the image"):
        f.recheck(client, drive, on_stick, **kw)


def test_preflight_size_and_missing_image(env, tmp_path):
    client, image, _stick, kw = env
    drive = find_drive(client, "/dev/sdb", **kw)
    assert f.preflight(image, drive) == []
    drive.size = 1000
    assert "bigger than the drive" in f.preflight(image, drive)[0]
    assert "not a file" in f.preflight(str(tmp_path / "missing.iso"), drive)[0]
    empty = tmp_path / "empty.iso"
    empty.write_bytes(b"")
    assert "empty" in f.preflight(str(empty), drive)[0]


def test_cancel_stops_writing(env):
    client, image, _stick, kw = env
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        f.flash(client, find_drive(client, "/dev/sdb", **kw), image, cancel=stop, **kw)
    assert ("power_off", "/org/freedesktop/UDisks2/drives/stick") not in client.calls


def test_no_verify_and_no_power_off(env):
    client, image, _stick, kw = env
    result = f.flash(client, find_drive(client, "/dev/sdb", **kw), image, verify=False, power_off=False, **kw)
    assert not result.verified and not result.powered_off
    names = [c[0] for c in client.calls]
    assert "open_for_backup" not in names and "power_off" not in names


def test_power_off_failure_is_a_note_not_an_error(env):
    client, image, _stick, kw = env

    def broken(path):
        raise RuntimeError("busy")
    client.power_off = broken
    result = f.flash(client, find_drive(client, "/dev/sdb", **kw), image, **kw)
    assert result.verified and not result.powered_off
    assert "busy" in result.note


def test_unmount_only_touches_mounted_filesystems(env):
    client, image, _stick, kw = env
    client.objs[B + "sdb1"][FS]["MountPoints"] = []
    f.flash(client, find_drive(client, "/dev/sdb", **kw), image, **kw)
    assert not any(c[0] == "unmount" for c in client.calls)

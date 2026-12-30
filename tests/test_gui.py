# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""The window, against the fake udisks2. Opens real windows, so it only runs when asked:

KITTY_USB_GUI_TESTS=1 python3 -m pytest tests/test_gui.py
"""

import hashlib
import os
import time

import pytest

if not os.environ.get("KITTY_USB_GUI_TESTS"):
    pytest.skip("set KITTY_USB_GUI_TESTS=1 to open the window", allow_module_level=True)

from fakes import B, FakeClient, typical_machine  # noqa: E402
from gi.repository import GLib  # noqa: E402

from kitty_usb import gui  # noqa: E402
from kitty_usb.releases import Release, ReleaseError  # noqa: E402

ISO = b"kitty" * 100_000
SHA = hashlib.sha256(ISO).hexdigest()
RELEASE = Release("iso-b001", "2026-12-29", "b001", "", False, "kittylinux-b001-x86_64.iso", "", len(ISO), "", "")


def wait_for(condition, seconds=5):
    context, end = GLib.MainContext.default(), time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        if not context.iteration(False):
            time.sleep(0.005)


@pytest.fixture(scope="module")
def app():
    app = gui.App()
    app.register()
    return app


@pytest.fixture
def make(app, tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "download_dir", lambda: str(tmp_path))
    monkeypatch.setattr(gui, "list_releases", lambda: [RELEASE])
    monkeypatch.setattr("kitty_usb.releases.fetch_release_checksum", lambda tag, name: SHA)
    monkeypatch.setattr("kitty_usb.flash.time.sleep", lambda s: None)
    stick = tmp_path / "fake-sdb"
    stick.write_bytes(b"")
    windows = []

    def build():
        client = FakeClient(typical_machine(), {B + "sdb": str(stick)})
        w = gui.Window(app, client)
        windows.append(w)
        w.present()
        wait_for(lambda: w.release or w.release_error)
        return w, client, stick
    yield build
    for w in windows:
        w.busy = False
        w.close()


def texts(drop):
    model = drop.get_model()
    return [model.get_string(i) for i in range(model.get_n_items())]


def pick(w, mode):
    w.boot_list.set_selected(w.boot_modes.index(mode))


def erased(client):
    return [c for c in client.calls if c[0].startswith(("open_for_restore", "new_"))]


def start(w, answer="erase"):
    w.dialog = None
    w.start.emit("clicked")
    wait_for(lambda: w.dialog)
    body = w.dialog.get_heading() + w.dialog.get_body()
    assert "SanDisk Cruzer Blade" in body and "16.0 GB" in body and "/dev/sdb" in body
    w.dialog.emit("response", answer)
    w.dialog.force_close()
    return body


def test_nothing_is_picked_and_unsafe_disks_are_hidden(make):
    w, _client, _stick = make()
    assert texts(w.device_list) == ["Choose a drive", "SanDisk Cruzer Blade (16.0 GB, /dev/sdb)",
                                    "Samsung Portable SSD T7 (1.0 TB, /dev/sdc)"]
    assert w.drive is None and not w.start.get_sensitive()
    assert texts(w.boot_list)[0] == "Newest KittyLinux: b001 (500.0 kB)"
    assert texts(w.fs_list) == ["FAT32", "exFAT", "ext4"]


def test_newest_kittylinux_is_downloaded_and_written(make, monkeypatch, tmp_path):
    w, _client, stick = make()

    def download(release, folder, progress, cancel):
        (tmp_path / release.iso_name).write_bytes(ISO)
        progress(len(ISO), len(ISO))
        return str(tmp_path / release.iso_name)
    monkeypatch.setattr(gui, "download", download)
    w.device_list.set_selected(1)
    assert not w.format_options.get_sensitive()
    assert "b001" in start(w)
    wait_for(lambda: w.status.get_label().startswith("Done"))
    assert stick.read_bytes() == ISO and "unplug" in w.status.get_label()


def test_failed_download_writes_nothing(make, monkeypatch):
    w, client, _stick = make()

    def download(*_a):
        raise ReleaseError("no internet")
    monkeypatch.setattr(gui, "download", download)
    w.device_list.set_selected(1)
    start(w)
    wait_for(lambda: "no internet" in w.status.get_label())
    assert erased(client) == [] and w.start.get_sensitive()


def test_iso_file(make, tmp_path):
    w, client, stick = make()
    iso = tmp_path / "other.iso"
    iso.write_bytes(ISO)
    w.set_image(str(iso))
    w.device_list.set_selected(1)
    assert "can't be checked" in start(w, "cancel")
    assert erased(client) == []
    (tmp_path / "other.iso.sha256").write_text(f"{SHA}  other.iso\n")
    w.checked.clear()
    assert "can't be checked" not in start(w)
    wait_for(lambda: w.status.get_label().startswith("Done"))
    assert stick.read_bytes() == ISO


def test_damaged_iso_is_refused(make, tmp_path):
    w, client, _stick = make()
    (tmp_path / "bad.iso").write_bytes(ISO)
    (tmp_path / "bad.iso.sha256").write_text(f"{'0' * 64}  bad.iso\n")
    w.set_image(str(tmp_path / "bad.iso"))
    w.device_list.set_selected(1)
    w.start.emit("clicked")
    wait_for(lambda: "damaged" in w.status.get_label())
    assert not hasattr(w, "dialog") and erased(client) == []


def test_format(make):
    w, client, _stick = make()
    w.device_list.set_selected(1)
    pick(w, gui.FORMAT)
    assert w.format_options.get_sensitive() and not w.boot_options.get_sensitive()
    w.label_entry.set_text("kitty")
    w.fs_list.set_selected(1)
    start(w, "cancel")
    assert erased(client) == []
    assert "exFAT, label kitty" in start(w)
    wait_for(lambda: w.status.get_label().startswith("Done"))
    assert erased(client)[-1][-2:] == ("exfat", "kitty")


def test_bad_label_is_refused(make):
    w, client, _stick = make()
    w.device_list.set_selected(1)
    pick(w, gui.FORMAT)
    w.label_entry.set_text("much too long for this")
    w.start.emit("clicked")
    assert "too long" in w.status.get_label() and erased(client) == []


def test_big_drives_get_exfat_unless_the_user_chose(make):
    w, _client, _stick = make()
    w.device_list.set_selected(2)
    assert w.fs_list.get_selected() == 1
    w.fs_list.set_selected(2)
    w.device_list.set_selected(1)
    assert w.fs_list.get_selected() == 2


def test_unplugging_forgets_the_drive(make):
    w, client, _stick = make()
    w.device_list.set_selected(1)
    w.refresh_drives()
    assert w.drive.device == "/dev/sdb"
    for path in [p for p in client.objs if p.endswith(("/stick", "/sdb", "/sdb1"))]:
        del client.objs[path]
    w.refresh_drives()
    assert w.drive is None and w.device_list.get_selected() == 0 and not w.start.get_sensitive()


def test_cancel(make, monkeypatch):
    w, client, _stick = make()

    def slow(_client, _drive, _fs, _label, _quick, _progress, cancel):
        assert cancel.wait(5)
        raise gui.Cancelled()
    monkeypatch.setattr(gui, "format_drive", slow)
    w.device_list.set_selected(1)
    pick(w, gui.FORMAT)
    start(w)
    assert w.busy and w.close_button.get_label() == "CANCEL" and not w.controls.get_sensitive()
    w.close_button.emit("clicked")
    wait_for(lambda: not w.busy)
    assert "Cancelled" in w.status.get_label() and w.close_button.get_label() == "CLOSE"


def test_no_internet(make, monkeypatch):
    monkeypatch.setattr(gui, "list_releases", lambda: (_ for _ in ()).throw(ReleaseError("Are you online?")))
    w, _client, _stick = make()
    w.device_list.set_selected(1)
    assert "online" in w.status.get_label() and not w.start.get_sensitive()
    pick(w, gui.FORMAT)
    assert w.start.get_sensitive()

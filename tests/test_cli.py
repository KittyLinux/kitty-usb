# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import hashlib
import io
import json
import os
import sys

import pytest
from conftest import MOUNTINFO, SWAPS
from fakes import B, FakeClient, typical_machine

from kitty_usb import cli, drives
from kitty_usb.releases import Release

DATA = b"kitty" * 10000
SHA = hashlib.sha256(DATA).hexdigest()


@pytest.fixture
def fake(monkeypatch, tmp_path, sysfs):
    stick = tmp_path / "fake-sdb"
    stick.write_bytes(b"")
    client = FakeClient(typical_machine(), {B + "sdb": str(stick)})
    monkeypatch.setattr(cli, "udisks_client", lambda: client)
    real_system, real_holding = drives.system_disks, drives.disks_holding
    monkeypatch.setattr(drives, "system_disks", lambda *a, **k: real_system(MOUNTINFO, SWAPS, sysfs))
    monkeypatch.setattr(drives, "disks_holding", lambda path, *a, **k: real_holding(path, MOUNTINFO, sysfs))
    monkeypatch.setattr("kitty_usb.flash.time.sleep", lambda s: None)
    image = tmp_path / "custom.iso"
    image.write_bytes(DATA)
    (tmp_path / "custom.iso.sha256").write_text(f"{SHA}  custom.iso\n")
    return client, str(image), stick


def tty(monkeypatch, answers):
    monkeypatch.setattr("sys.stdin", io.StringIO())
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))


def test_version(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert "kitty-usb 0.2.0" in capsys.readouterr().out


def test_help_lists_the_commands(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    for flag in ("--cli", "--list-drives", "--list-isos", "--verify", "--download", "--flash", "--device", "--json"):
        assert flag in out


def test_list_drives_json(fake, capsys):
    assert cli.main(["--list-drives", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [d["device"] for d in data] == ["/dev/sdb", "/dev/sdc"]


def test_list_drives_all_shows_reasons(fake, capsys):
    assert cli.main(["--list-drives", "--all"]) == 0
    out = capsys.readouterr().out
    assert "hidden: holds your running system" in out


def test_flash_needs_an_explicit_device(fake, capsys):
    _client, image, _stick = fake
    assert cli.main(["--flash", image]) == cli.EXIT_USAGE
    assert "never picks a drive" in capsys.readouterr().err


def test_device_without_flash_is_a_usage_error():
    with pytest.raises(SystemExit) as e:
        cli.main(["--list-drives", "--device", "/dev/sdb"])
    assert e.value.code == 2


def test_flash_refuses_the_system_disk(fake, capsys):
    client, image, _stick = fake
    assert cli.main(["--flash", image, "--device", "/dev/nvme0n1", "--yes"]) == cli.EXIT_ERROR
    assert "running system" in capsys.readouterr().err
    assert not [c for c in client.calls if c[0].startswith("open_")]


def test_flash_refuses_a_partition(fake, capsys):
    _client, image, _stick = fake
    assert cli.main(["--flash", image, "--device", "/dev/sdb1", "--yes"]) == cli.EXIT_ERROR
    assert "is a partition of /dev/sdb" in capsys.readouterr().err


def test_flash_wrong_confirmation_writes_nothing(fake, monkeypatch, capsys):
    client, image, stick = fake
    tty(monkeypatch, ["/dev/sdc"])
    assert cli.main(["--flash", image, "--device", "/dev/sdb", "--offline"]) == cli.EXIT_CANCELLED
    assert stick.read_bytes() == b""
    assert "Nothing was written" in capsys.readouterr().out


def test_flash_without_terminal_or_yes_writes_nothing(fake, monkeypatch, capsys):
    client, image, stick = fake
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert cli.main(["--flash", image, "--device", "/dev/sdb", "--offline"]) == cli.EXIT_CANCELLED
    assert stick.read_bytes() == b""


def test_flash_confirmed_by_typing_the_device(fake, monkeypatch, capsys):
    client, image, stick = fake
    tty(monkeypatch, ["/dev/sdb"])
    assert cli.main(["--flash", image, "--device", "/dev/sdb", "--offline"]) == 0
    assert stick.read_bytes() == DATA
    out = capsys.readouterr().out
    assert "verified" in out and "powered off" in out


def test_flash_refuses_a_bad_checksum(fake, tmp_path, capsys):
    client, image, stick = fake
    (tmp_path / "custom.iso.sha256").write_text(f"{'0' * 64}  custom.iso\n")
    assert cli.main(["--flash", image, "--device", "/dev/sdb", "--yes", "--offline"]) == cli.EXIT_CHECKSUM
    assert stick.read_bytes() == b""


def test_flash_unchecked_image_needs_consent(fake, tmp_path, monkeypatch):
    client, image, stick = fake
    os.remove(tmp_path / "custom.iso.sha256")
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert cli.main(["--flash", image, "--device", "/dev/sdb", "--offline"]) == cli.EXIT_CHECKSUM
    assert stick.read_bytes() == b""


def test_verify_exit_codes(fake, tmp_path, capsys):
    _client, image, _stick = fake
    assert cli.main(["--verify", image, "--offline"]) == 0
    assert cli.main(["--verify", image, "--offline", "--checksum", "1" * 64]) == cli.EXIT_CHECKSUM
    capsys.readouterr()
    assert cli.main(["--verify", image, "--offline", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def test_banner_is_pink_on_a_colour_terminal(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    out = FakeTTY()
    cli.print_banner(cli.build_parser().parse_args(["--list-drives"]), out)
    text = out.getvalue()
    assert cli.PINK in text and "|___/" in text and "v0.2.0" in text
    plain = cli.render_banner(False)
    assert max(len(line) for line in plain.splitlines()) < 80
    assert "\033[" not in plain


def test_banner_is_plain_with_no_color(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = FakeTTY()
    cli.print_banner(cli.build_parser().parse_args(["--list-drives"]), out)
    assert out.getvalue().startswith(cli.BANNER) and "\033[" not in out.getvalue()


def test_no_banner_for_pipes_json_help_or_version(fake, capsys, monkeypatch):
    # stdout is not a terminal under pytest's capture: scripted output stays clean
    assert cli.main(["--list-drives"]) == 0
    assert cli.BANNER not in capsys.readouterr().out
    out = FakeTTY()
    assert not cli.banner_wanted(cli.build_parser().parse_args(["--list-drives", "--json"]), out)
    monkeypatch.setattr("sys.stdout", FakeTTY())
    for flag in ("--help", "--version"):
        with pytest.raises(SystemExit):
            cli.main([flag])
        assert "|___/" not in sys.stdout.getvalue()


def formatted(client):
    return [c for c in client.calls if c[0].startswith("new_")]


def test_format_confirmed_by_typing_the_device(fake, monkeypatch, capsys):
    client, _image, _stick = fake
    tty(monkeypatch, ["/dev/sdb"])
    assert cli.main(["--format", "--device", "/dev/sdb", "--fs", "exfat", "--label", "Kitty"]) == 0
    assert formatted(client)[1][-2:] == ("exfat", "Kitty")
    out = capsys.readouterr().out
    assert "ERASE EVERYTHING" in out and "SanDisk Cruzer Blade" in out and "16.0 GB" in out
    assert "/dev/sdb1 is exFAT" in out


def test_format_not_confirmed_changes_nothing(fake, monkeypatch, capsys):
    client, _image, _stick = fake
    tty(monkeypatch, ["yes"])
    assert cli.main(["--format", "--device", "/dev/sdb"]) == cli.EXIT_CANCELLED
    monkeypatch.setattr("sys.stdin", io.StringIO())  # no terminal and no --yes
    assert cli.main(["--format", "--device", "/dev/sdb"]) == cli.EXIT_CANCELLED
    assert formatted(client) == []
    assert "Nothing was erased" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["--device", "/dev/nvme0n1"], ["--device", "/dev/nvme0n1", "--allow-fixed"], ["--device", "/dev/sda"],
    ["--device", "/dev/sdb1"], ["--device", "/dev/sdb", "--label", "much too long"]])
def test_format_refusals(fake, argv):
    client, _image, _stick = fake
    assert cli.main(["--format", "--yes", *argv]) == cli.EXIT_ERROR
    assert formatted(client) == []


def test_format_usage_errors(fake):
    assert cli.main(["--format"]) == cli.EXIT_USAGE
    for argv in (["--fs", "ext4"], ["--list-drives", "--label", "X"], ["--format", "--fs", "ntfs"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == 2


def test_interactive_format(fake, monkeypatch, tmp_path, capsys):
    client, _image, _stick = fake
    monkeypatch.setattr(cli, "local_isos", lambda folders: [])
    # no image, first drive, FAT32, a label, then the device path
    tty(monkeypatch, ["3", "1", "1", "kitty", "/dev/sdb"])
    assert cli.main(["--cli"]) == 0
    assert formatted(client)[1][-2:] == ("vfat", "KITTY")


def release(edition):
    return Release("iso-b001", "2027-01-05", "KittyLinux b001", "", False, f"kittylinux-b001-{edition}-x86_64.iso",
                   "https://archive.org/x.iso", 2_000_000_000, "", "", edition, edition.title(), f"about {edition}")


def test_list_isos_shows_the_editions(monkeypatch, capsys):
    monkeypatch.setattr(cli, "newest_editions", lambda: [release("plasma"), release("deck")])
    monkeypatch.setattr(cli, "list_releases", lambda: [])
    monkeypatch.setattr(cli, "local_isos", lambda folders: [])
    assert cli.main(["--list-isos"]) == 0
    out = capsys.readouterr().out
    assert "KittyLinux b001, the newest" in out and "deck" in out and "about deck" in out
    assert cli.main(["--list-isos", "--json"]) == 0
    assert [e["edition"] for e in json.loads(capsys.readouterr().out)["editions"]] == ["plasma", "deck"]


def test_download_an_edition(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("kitty_usb.releases.newest_editions", lambda get: [release("plasma"), release("deck")])
    got = []
    monkeypatch.setattr(cli, "download", lambda rel, dest, progress, on_source: got.append(rel.edition) or "x.iso")
    assert cli.main(["--download", "latest", "--edition", "deck", "--output", str(tmp_path)]) == 0
    assert cli.main(["--download", "latest", "--output", str(tmp_path)]) == 0
    assert got == ["deck", "plasma"]
    assert cli.main(["--download", "latest", "--edition", "nope"]) == cli.EXIT_ERROR
    assert "no 'nope' edition" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        cli.main(["--list-isos", "--edition", "deck"])
    assert e.value.code == 2


def test_flash_an_iso_in_parts(fake, tmp_path, capsys):
    client, _image, stick = fake
    for n in (1, 2):
        (tmp_path / f"custom.iso.{n:03d}").write_bytes(DATA[(n - 1) * 30_000:n * 30_000])
    first = str(tmp_path / "custom.iso.001")
    assert cli.main(["--verify", first, "--offline"]) == 0
    assert cli.main(["--flash", first, "--device", "/dev/sdb", "--offline", "--yes"]) == 0
    assert stick.read_bytes() == DATA
    assert "write custom.iso (50.0 kB)" in capsys.readouterr().out
    (tmp_path / "custom.iso.003").write_bytes(b"x")
    os.remove(tmp_path / "custom.iso.002")
    client.calls.clear()
    assert cli.main(["--flash", first, "--device", "/dev/sdb", "--offline", "--yes"]) == cli.EXIT_ERROR
    assert "custom.iso.002" in capsys.readouterr().err
    assert not [c for c in client.calls if c[0].startswith("open_")]

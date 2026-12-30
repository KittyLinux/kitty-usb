# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import hashlib
import threading

import pytest

from kitty_usb import checksum as c

DATA = b"KittyLinux " * 1000
SHA = hashlib.sha256(DATA).hexdigest()
OTHER = "0" * 64
NAME = "kittylinux-2026.12.15-x86_64.iso"


@pytest.fixture
def iso(tmp_path):
    p = tmp_path / NAME
    p.write_bytes(DATA)
    return p


@pytest.mark.parametrize("text,expected", [
    (f"{SHA}  {NAME}\n", [(SHA, NAME)]),
    (f"{SHA} *{NAME}\n", [(SHA, NAME)]),
    (f"SHA256 ({NAME}) = {SHA}\n", [(SHA, NAME)]),
    (f"{SHA.upper()}\n", [(SHA, None)]),
    (f"# comment\n\n{SHA}  a.iso\n{OTHER}  b.iso\n", [(SHA, "a.iso"), (OTHER, "b.iso")]),
    ("not a checksum\n", []),
])
def test_parse_checksums(text, expected):
    assert c.parse_checksums(text) == expected


def test_expected_for_picks_the_named_line():
    text = f"{OTHER}  other.iso\n{SHA}  dir/{NAME}\n"
    assert c.expected_for(text, f"/somewhere/{NAME}") == SHA


def test_expected_for_single_entry_any_name():
    assert c.expected_for(f"{SHA}  renamed.iso\n", NAME) == SHA


def test_expected_for_errors():
    with pytest.raises(c.ChecksumError, match="No SHA-256"):
        c.expected_for("hello", NAME)
    with pytest.raises(c.ChecksumError, match="no line for"):
        c.expected_for(f"{SHA}  a.iso\n{OTHER}  b.iso\n", NAME)


def test_sha256_file_reports_progress_and_can_be_cancelled(iso):
    seen = []
    assert c.sha256_file(iso, progress=lambda d, t: seen.append((d, t))) == SHA
    assert seen[-1] == (len(DATA), len(DATA))
    stop = threading.Event()
    stop.set()
    with pytest.raises(c.Cancelled):
        c.sha256_file(iso, cancel=stop)


def test_find_checksum_file(iso, tmp_path):
    assert c.find_checksum_file(iso) is None
    (tmp_path / "SHA256SUMS").write_text(f"{OTHER}  unrelated.iso\n{SHA}  x.iso\n")
    assert c.find_checksum_file(iso) is None  # several lines, none for our file
    (tmp_path / (NAME + ".sha256")).write_text(f"{SHA}  {NAME}\n")
    assert c.find_checksum_file(iso) == str(tmp_path / (NAME + ".sha256"))


def test_kittylinux_tag():
    assert c.kittylinux_tag(f"/x/{NAME}") == "iso-2026.12.15"
    assert c.kittylinux_tag("/x/archlinux-2026.12.01-x86_64.iso") is None


@pytest.mark.parametrize("version", ["a001", "b001", "r012", "2026.12.17"])
def test_kittylinux_tag_accepts_both_name_forms(version):
    assert c.kittylinux_tag(f"/x/kittylinux-{version}-x86_64.iso") == f"iso-{version}"


@pytest.mark.parametrize("version", ["b1", "b0001", "x001", "B001", "b001-1", "2026.12", ""])
def test_kittylinux_tag_rejects_other_names(version):
    assert c.kittylinux_tag(f"/x/kittylinux-{version}-x86_64.iso") is None


def test_verify_checks_the_release_of_a_versioned_iso(tmp_path):
    name = "kittylinux-b001-x86_64.iso"
    data = b"kitty"
    (tmp_path / name).write_bytes(data)
    asked = []

    def fetch(tag, iso_name):
        asked.append((tag, iso_name))
        return hashlib.sha256(data).hexdigest()
    assert c.verify_image(str(tmp_path / name), fetch_release=fetch).ok
    assert asked == [("iso-b001", name)]


def test_verify_ok_with_local_file_and_release(iso, tmp_path):
    (tmp_path / (NAME + ".sha256")).write_text(f"{SHA}  {NAME}\n")
    r = c.verify_image(str(iso), fetch_release=lambda tag, name: SHA)
    assert r.status == "ok" and r.ok
    assert [s for s, _ in r.expected][-1] == "KittyLinux release iso-2026.12.15"
    assert r.kittylinux_tag == "iso-2026.12.15"


def test_verify_detects_a_tampered_local_checksum(iso, tmp_path):
    # Someone swapped both the ISO and its .sha256: the release checksum still catches it.
    (tmp_path / (NAME + ".sha256")).write_text(f"{SHA}  {NAME}\n")
    r = c.verify_image(str(iso), fetch_release=lambda tag, name: OTHER)
    assert r.status == "mismatch"
    assert r.mismatches == [("KittyLinux release iso-2026.12.15", OTHER)]


def test_verify_offline_falls_back_to_local_file(iso, tmp_path):
    (tmp_path / (NAME + ".sha256")).write_text(f"{SHA}  {NAME}\n")

    def offline(tag, name):
        raise OSError("network is unreachable")

    r = c.verify_image(str(iso), fetch_release=offline)
    assert r.status == "ok"
    assert "network is unreachable" in r.notes[0]


def test_verify_unknown_without_any_checksum(tmp_path):
    p = tmp_path / "other.iso"
    p.write_bytes(DATA)
    r = c.verify_image(str(p))
    assert r.status == "unknown" and not r.ok
    assert r.actual == SHA


def test_verify_with_hex_and_file_arguments(iso, tmp_path):
    assert c.verify_image(str(iso), checksum=SHA.upper(), check_release=False).ok
    assert c.verify_image(str(iso), checksum=OTHER, check_release=False).status == "mismatch"
    sums = tmp_path / "sums.txt"
    sums.write_text(f"SHA256 ({NAME}) = {SHA}\n")
    assert c.verify_image(str(iso), checksum=str(sums), check_release=False).ok


def test_verify_missing_file():
    with pytest.raises(c.ChecksumError):
        c.verify_image("/nonexistent.iso")


@pytest.mark.parametrize("edition", ["deck", "nvidia", "something-new", "gen2"])
def test_kittylinux_tag_of_an_edition(edition):
    assert c.kittylinux_tag(f"/x/kittylinux-b001-{edition}-x86_64.iso") == "iso-b001"
    assert c.kittylinux_tag(f"/x/kittylinux-b001-{edition}-x86_64.iso\n") is None

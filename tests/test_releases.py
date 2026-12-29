# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import hashlib
import io
import json
import os

import pytest

from kitty_usb import releases as r
from kitty_usb.checksum import ChecksumError

ISO = b"\x00KITTY" * 5000
SHA = hashlib.sha256(ISO).hexdigest()
DL = "https://github.com/KittyLinux/kittylinux/releases/download"


def rel(tag, *, draft=False, prerelease=False, iso=True, sha=True, published="2026-12-15T19:55:03Z"):
    name = f"kittylinux-{tag[4:]}-x86_64.iso"
    assets = []
    if iso:
        assets.append({"name": name, "size": len(ISO), "browser_download_url": f"{DL}/{tag}/{name}"})
    if sha:
        assets.append({"name": name + ".sha256", "size": 99, "browser_download_url": f"{DL}/{tag}/{name}.sha256"})
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "assets": assets,
            "published_at": published}


API_LIST = [
    rel("iso-2026.12.15"),
    rel("iso-2027.01.20", prerelease=True),
    rel("iso-2027.02.01", draft=True),
    rel("iso-2026.11.30"),
    rel("v1.0"),
    rel("iso-2026.12.01", iso=False),
]


def fake_get(extra=None, api_list=API_LIST):
    pages = {f"{r.API}/releases?per_page=100": json.dumps(api_list).encode()}
    for item in api_list:
        pages[f"{r.API}/releases/tags/{item['tag_name']}"] = json.dumps(item).encode()
        for a in item["assets"]:
            if a["name"].endswith(".sha256"):
                pages[a["browser_download_url"]] = f"{SHA}  {a['name'][:-7]}\n".encode()
    pages.update(extra or {})

    def get(url, timeout=30):
        if url not in pages:
            raise r.ReleaseError(f"Not found on GitHub: {url}")
        return pages[url]
    return get


def test_list_releases_newest_first_without_drafts_or_prereleases():
    tags = [x.tag for x in r.list_releases(get=fake_get())]
    assert tags == ["iso-2026.12.15", "iso-2026.11.30"]
    tags = [x.tag for x in r.list_releases(include_prereleases=True, get=fake_get())]
    assert tags[0] == "iso-2027.01.20"


def test_latest_and_named_release():
    latest = r.get_release("latest", get=fake_get())
    assert latest.tag == "iso-2026.12.15"
    assert latest.iso_name == "kittylinux-2026.12.15-x86_64.iso"
    assert latest.date == "2026-12-15"
    assert r.get_release("iso-2026.11.30", get=fake_get()).tag == "iso-2026.11.30"
    with pytest.raises(r.ReleaseError, match="not a release"):
        r.get_release("v1.0", get=fake_get())


# Out of order on purpose; b002 was published after r001
MIXED = [rel(tag, published=day + "T10:00:00Z") for tag, day in [
    ("iso-b002", "2027-06-01"), ("iso-2026.12.17", "2026-12-17"), ("iso-a010", "2027-01-10"),
    ("iso-r001", "2027-05-01"), ("iso-2027.12.31", "2027-12-31"), ("iso-b010", "2027-03-01"),
    ("iso-a002", "2027-01-02"), ("iso-b1", "2028-01-01"), ("iso-x001", "2028-01-01")]]


def test_versions_sort_above_dates_and_a_b_r():
    tags = [x.tag for x in r.list_releases(get=fake_get(api_list=MIXED))]
    assert tags == ["iso-r001", "iso-b010", "iso-b002", "iso-a010", "iso-a002", "iso-2027.12.31", "iso-2026.12.17"]


def test_latest_is_the_first_version_once_there_is_one():
    get = fake_get(api_list=[*API_LIST, rel("iso-b001", published="2026-12-30T08:00:00Z")])
    latest = r.get_release("latest", get=get)
    assert (latest.tag, latest.version, latest.date) == ("iso-b001", "b001", "2026-12-30")
    assert latest.iso_name == "kittylinux-b001-x86_64.iso"
    assert r.get_release("iso-b001", get=get) == latest
    assert r.fetch_release_checksum("iso-b001", latest.iso_name, get=get) == SHA
    assert r.get_release("iso-2026.12.15", get=get).version == "2026.12.15"


def test_version_without_publish_date():
    assert r.parse_release(rel("iso-b001", published=None)).date == ""


@pytest.mark.parametrize("tag", ["iso-b1", "iso-x001", "iso-B001", "iso-b0001", "iso-2026.12", "b001"])
def test_other_tags_are_rejected(tag):
    assert r.parse_release(rel(tag)) is None
    with pytest.raises(r.ReleaseError, match="not a release.*iso-b001"):
        r.get_release(tag, get=fake_get())


def test_fetch_release_checksum():
    assert r.fetch_release_checksum("iso-2026.12.15", "kittylinux-2026.12.15-x86_64.iso", get=fake_get()) == SHA
    with pytest.raises(r.ReleaseError, match="not other.iso"):
        r.fetch_release_checksum("iso-2026.12.15", "other.iso", get=fake_get())


def test_release_without_sha256_file():
    rel_ = r.parse_release(rel("iso-2026.12.15", sha=False))
    with pytest.raises(r.ReleaseError, match="no .*sha256"):
        r.release_checksum(rel_, get=fake_get())


class Response(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


def test_download_checks_the_release_checksum(tmp_path):
    latest = r.get_release(get=fake_get())
    seen = []
    path = r.download(latest, str(tmp_path), progress=lambda d, t: seen.append(d), get=fake_get(),
                      opener=lambda url: Response(ISO))
    assert open(path, "rb").read() == ISO
    assert open(path + ".sha256").read() == f"{SHA}  {latest.iso_name}\n"
    assert seen[-1] == len(ISO)
    assert not os.path.exists(path + ".part")


def test_download_damaged_file_is_not_kept(tmp_path):
    latest = r.get_release(get=fake_get())
    with pytest.raises(ChecksumError, match="damaged"):
        r.download(latest, str(tmp_path), get=fake_get(), opener=lambda url: Response(ISO[:-1] + b"X"))
    assert not os.path.exists(tmp_path / latest.iso_name)
    assert not os.path.exists(tmp_path / (latest.iso_name + ".part"))


def test_download_reuses_a_good_existing_file(tmp_path):
    latest = r.get_release(get=fake_get())
    (tmp_path / latest.iso_name).write_bytes(ISO)

    def no_network(url):
        raise AssertionError("should not download again")
    assert r.download(latest, str(tmp_path), get=fake_get(), opener=no_network).endswith(latest.iso_name)


def test_local_isos(tmp_path):
    (tmp_path / "a.iso").write_bytes(b"1")
    (tmp_path / "b.txt").write_bytes(b"1")
    assert [os.path.basename(p) for p, _ in r.local_isos([str(tmp_path), "/nonexistent"])] == ["a.iso"]

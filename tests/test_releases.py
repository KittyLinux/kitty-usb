# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
import hashlib
import io
import json
import os
from dataclasses import replace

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
                      opener=lambda url, offset: Response(ISO))
    assert open(path, "rb").read() == ISO
    assert open(path + ".sha256").read() == f"{SHA}  {latest.iso_name}\n"
    assert seen[-1] == len(ISO)
    assert not os.path.exists(path + ".part")


def test_download_damaged_file_is_not_kept(tmp_path):
    latest = r.get_release(get=fake_get())
    with pytest.raises(ChecksumError, match="damaged"):
        r.download(latest, str(tmp_path), get=fake_get(), opener=lambda url, offset: Response(ISO[:-1] + b"X"))
    assert not os.path.exists(tmp_path / latest.iso_name)
    assert not os.path.exists(tmp_path / (latest.iso_name + ".part"))


def test_download_reuses_a_good_existing_file(tmp_path):
    latest = r.get_release(get=fake_get())
    (tmp_path / latest.iso_name).write_bytes(ISO)

    def no_network(url, offset):
        raise AssertionError("should not download again")
    assert r.download(latest, str(tmp_path), get=fake_get(), opener=no_network).endswith(latest.iso_name)


def test_local_isos(tmp_path):
    (tmp_path / "a.iso").write_bytes(b"1")
    (tmp_path / "b.txt").write_bytes(b"1")
    assert [os.path.basename(p) for p, _ in r.local_isos([str(tmp_path), "/nonexistent"])] == ["a.iso"]


# ---- the website's list of editions

def entry(id_, **change):
    iso = "kittylinux-b001-x86_64.iso" if id_ == "standard" else f"kittylinux-b001-{id_}-x86_64.iso"
    return {"id": id_, "name": id_.title(), "about": f"about {id_}", "iso": iso, "size": len(ISO), "sha256": SHA,
            "url": f"https://archive.org/download/kittylinux-b001/{iso}", **change}


def listing(*editions, version="b001"):
    return {r.LIST_URL: json.dumps({"version": version, "date": "2027-01-05", "editions": list(editions)}).encode()}


def test_newest_comes_from_the_list_and_the_first_edition_is_the_default():
    ids = ["plasma", "xfce", "text", "nvidia", "amd", "deck", "cinema", "server", "something-new"]
    get = fake_get(listing(*map(entry, ids)))
    assert [e.edition for e in r.newest_editions(get)] == ids
    latest = r.get_release("latest", get)
    assert (latest.edition, latest.version, latest.iso_size) == ("plasma", "b001", len(ISO))
    # the list decides the order, also when it has a "standard" further down
    assert r.get_release("latest", fake_get(listing(entry("xfce"), entry("standard")))).edition == "xfce"
    assert r.get_release("latest", get, "deck").iso_name == "kittylinux-b001-deck-x86_64.iso"
    assert r.get_release("iso-b001", get, "deck").about == "about deck"
    with pytest.raises(r.ReleaseError, match="no 'standard' edition.*plasma, xfce, text"):
        r.get_release("latest", get, "standard")


@pytest.mark.parametrize("page", [
    b"not json", b"[]", b"null", b'{"version": "b001"}', b'{"version": "b001", "editions": []}',
    b'{"version": 1, "editions": [{}]}', b'{"version": "b001", "editions": [null, 3, "x", {}]}'])
def test_github_is_used_without_a_usable_list(page):
    assert r.get_release("latest", fake_get({r.LIST_URL: page})).tag == "iso-2026.12.15"
    assert r.get_release("latest", fake_get()).tag == "iso-2026.12.15"


@pytest.mark.parametrize("change", [
    {"id": "../x"}, {"id": None}, {"id": ["deck"]}, {"size": "12"}, {"size": 0}, {"size": True}, {"sha256": "abc"},
    {"sha256": None}, {"iso": "../../kittylinux-b001-x86_64.iso"}, {"iso": "kittylinux-b002-deck-x86_64.iso"},
    {"iso": "evil.iso"}, {"url": "https://example.com/kittylinux-b001-deck-x86_64.iso"}, {"url": None}])
def test_odd_entries_are_left_out(change):
    editions = r.newest_editions(fake_get(listing(entry("deck", **change), entry("plasma"))))
    assert [e.edition for e in editions] == ["plasma"]


def test_optional_fields_and_unsafe_text():
    bare = entry("amd")
    del bare["name"], bare["about"]
    odd = entry("deck", name="De\x1b[31mck", about=5, more="ignored")
    amd, deck = r.newest_editions(fake_get(listing(bare, odd)))
    assert (amd.edition_name, amd.about) == ("AMD", "")
    assert (deck.edition_name, deck.about) == ("De[31mck", "")


@pytest.mark.parametrize(("url", "ok"), [
    ("https://archive.org/download/a/b.iso", True), ("https://ia800.us.archive.org/1/b.iso", True),
    ("https://github.com/KittyLinux/kittylinux/releases/download/a/b.iso", True),
    ("http://archive.org/b.iso", False), ("https://archive.org.evil.com/b.iso", False),
    ("https://evilarchive.org/b.iso", False), ("https://archive.org@evil.com/b.iso", False),
    ("https://me@archive.org/b.iso", False), ("https://archive.org:8443/b.iso", False),
    ("https://archive.org:x/b.iso", False), ("file:///etc/passwd", False), ("", False)])
def test_allowed_urls(url, ok):
    assert r.allowed_url(url) is ok


def test_redirects_are_checked_too():
    handler = r._CheckedRedirects()
    request = r.urllib.request.Request("https://archive.org/b.iso", headers={"Range": "bytes=5-"})
    good = handler.redirect_request(request, None, 302, "", {}, "https://ia600.us.archive.org/b.iso")
    assert good.get_header("Range") == "bytes=5-"
    assert handler.redirect_request(request, None, 302, "", {}, "https://release-assets.githubusercontent.com/b")
    for url in ("http://ia600.us.archive.org/b.iso", "https://example.com/b.iso"):
        with pytest.raises(r.ReleaseError, match="doesn't trust"):
            handler.redirect_request(request, None, 302, "", {}, url)


def test_github_release_with_several_isos():
    data = rel("iso-b001")
    for id_ in ("amd", "deck"):  # both sort before the standard ISO
        name = f"kittylinux-b001-{id_}-x86_64.iso"
        data["assets"] += [{"name": name, "size": 5, "browser_download_url": f"{DL}/{name}"},
                           {"name": name + ".sha256", "size": 5, "browser_download_url": f"{DL}/{name}.sha256"}]
    get = fake_get(api_list=[data])
    assert r.parse_release(data).iso_name == "kittylinux-b001-x86_64.iso"
    assert [e.edition for e in r.newest_editions(get)] == ["standard", "amd", "deck"]
    assert r.fetch_release_checksum("iso-b001", "kittylinux-b001-deck-x86_64.iso", get) == SHA


def test_github_release_without_a_standard_iso_keeps_the_usual_order():
    data = rel("iso-b002", iso=False, sha=False)
    data["assets"] = [{"name": f"kittylinux-b002-{id_}-x86_64.iso", "size": 5, "browser_download_url": DL}
                      for id_ in ("amd", "new", "text", "plasma", "xfce")]
    editions = r.newest_editions(fake_get(api_list=[data]))
    assert [e.edition for e in editions] == ["plasma", "xfce", "text", "amd", "new"]
    assert editions[0].edition_name == "KDE Plasma"
    assert r.parse_release(data).edition == "plasma"


def test_checksum_of_an_edition_comes_from_the_list():
    get = fake_get(listing(entry("deck")))
    assert r.fetch_release_checksum("iso-b001", "kittylinux-b001-deck-x86_64.iso", get) == SHA


# ---- downloads that break and go on

class Server:
    """Serves ISO, dropping the connection after `drop` bytes for each of the first drops."""

    def __init__(self, data=ISO, drops=(), ranges=True):
        self.data, self.drops, self.ranges, self.asked = data, list(drops), ranges, []

    def __call__(self, url, offset):
        self.asked.append(offset)
        partial = offset and self.ranges
        body = self.data[offset:] if partial else self.data
        response = Response(body[:self.drops.pop(0)] if self.drops else body)
        response.headers = {"Content-Length": str(len(body))}
        if partial:
            response.status = 206
            response.headers["Content-Range"] = f"bytes {offset}-{len(self.data) - 1}/{len(self.data)}"
        return response


@pytest.fixture
def deck(monkeypatch):
    monkeypatch.setattr(r, "_pause", lambda seconds, cancel: None)
    return r.get_release("latest", fake_get(listing(entry("deck"))), "deck")


def no_get(url, timeout=30):
    raise AssertionError("the checksum is in the list")


def test_a_broken_download_goes_on_where_it_stopped(deck, tmp_path):
    server = Server(drops=[1000, 500])
    path = r.download(deck, str(tmp_path), get=no_get, opener=server)
    assert open(path, "rb").read() == ISO and server.asked == [0, 1000, 1500]


def test_a_stopped_download_is_continued_next_time(deck, tmp_path):
    part = tmp_path / (deck.iso_name + ".part")
    with pytest.raises(r.ReleaseError, match="go on where it stopped"):
        r.download(deck, str(tmp_path), get=no_get, opener=Server(drops=[2000] + [0] * 10))
    assert part.read_bytes() == ISO[:2000]
    server = Server()
    assert open(r.download(deck, str(tmp_path), get=no_get, opener=server), "rb").read() == ISO
    assert server.asked == [2000] and not part.exists()


def test_a_leftover_of_another_file_starts_over(deck, tmp_path):
    (tmp_path / (deck.iso_name + ".part")).write_bytes(b"old" * 100)
    server = Server()
    assert open(r.download(deck, str(tmp_path), get=no_get, opener=server), "rb").read() == ISO
    assert server.asked == [300, 0]


def test_a_server_that_cannot_resume(deck, tmp_path):
    server = Server(drops=[1000], ranges=False)
    assert open(r.download(deck, str(tmp_path), get=no_get, opener=server), "rb").read() == ISO
    with pytest.raises(r.ReleaseError, match="keeps breaking"):
        r.download(deck, str(tmp_path / "2"), get=no_get, opener=Server(drops=[1000] * 9, ranges=False))


def test_wrong_size_is_refused(deck, tmp_path):
    for data in (ISO + b"more", ISO[:-5]):
        with pytest.raises(r.ReleaseError, match="isn't .* bytes"):
            r.download(deck, str(tmp_path), get=no_get, opener=Server(data))
    endless = Server(ISO + b"more")

    def no_length(url, offset):
        response = endless(url, offset)
        response.headers = {}
        return response
    with pytest.raises(r.ReleaseError, match="more than it should"):
        r.download(deck, str(tmp_path), get=no_get, opener=no_length)
    assert [p.name for p in tmp_path.iterdir()] == [deck.iso_name + ".sha256"]


def test_http_errors(deck, tmp_path):
    def answer(code, times):
        calls = []

        def opener(url, offset):
            calls.append(offset)
            if len(calls) <= times:
                raise r.urllib.error.HTTPError(url, code, "", {}, None)
            return Server()(url, offset)
        opener.calls = calls
        return opener
    gone = answer(404, 99)
    with pytest.raises(r.ReleaseError, match="HTTP 404"):
        r.download(deck, str(tmp_path), get=no_get, opener=gone)
    assert len(gone.calls) == 1
    assert r.download(deck, str(tmp_path), get=no_get, opener=answer(503, 3))


def test_untrusted_address_is_never_opened(deck, tmp_path):
    deck.iso_url = "https://example.com/x.iso"
    with pytest.raises(r.ReleaseError, match="doesn't download from"):
        r.download(deck, str(tmp_path), get=no_get, opener=None)


# ---- two sources, and ISOs in parts

ARCHIVE = "https://archive.org/download/kittylinux-b001/kittylinux-b001-deck-x86_64.iso"
CUTS = (0, 12_000, 24_000, len(ISO))
PIECES = [ISO[a:b] for a, b in zip(CUTS, CUTS[1:], strict=False)]
PARTS = [f"{DL}/iso-b001/kittylinux-b001-deck-x86_64.iso.{n:03d}" for n in (1, 2, 3)]


class Net:
    """Servers by address; asked is [(address, offset)]."""

    def __init__(self, servers):
        self.servers, self.asked = servers, []

    def __call__(self, url, offset):
        self.asked.append((url, offset))
        server = self.servers[url]
        if isinstance(server, Exception):
            raise server
        return server(url, offset)


def parts_net(archive, **parts):
    servers = {url: Server(piece) for url, piece in zip(PARTS, PIECES, strict=True)}
    return Net({ARCHIVE: archive, **servers, **{PARTS[int(k[1])]: v for k, v in parts.items()}})


@pytest.fixture
def both(monkeypatch):
    monkeypatch.setattr(r, "_pause", lambda seconds, cancel: None)
    return r.get_release("latest", fake_get(listing(entry("deck", github=PARTS))), "deck")


def get_it(release, folder, net):
    used = []
    path = r.download(release, str(folder), get=no_get, opener=net, on_source=lambda *a: used.append(a))
    assert open(path, "rb").read() == ISO
    assert sorted(os.listdir(folder)) == [release.iso_name, release.iso_name + ".sha256"]  # no parts left
    return [name for name, _problem in used]


def test_the_archive_is_used_first(both, tmp_path):
    net = parts_net(Server())
    assert get_it(both, tmp_path, net) == ["the Internet Archive"]
    assert net.asked == [(ARCHIVE, 0)]


@pytest.mark.parametrize("problem", [
    OSError("no route"), TimeoutError("timed out"), r.urllib.error.HTTPError(ARCHIVE, 503, "", {}, None),
    r.urllib.error.HTTPError(ARCHIVE, 404, "", {}, None), Server(ISO + b"x"), Server(drops=[0] * 9)])
def test_github_parts_when_the_archive_fails(both, tmp_path, problem):
    net = parts_net(problem)
    assert get_it(both, tmp_path, net) == ["the Internet Archive", "GitHub"]
    assert [a for a in net.asked if a[0] != ARCHIVE] == [(p, 0) for p in PARTS] * 2  # sizes, then the parts


def test_github_goes_on_where_the_archive_stopped(both, tmp_path):
    # the archive breaks for good at 15000: 3000 bytes into the second part
    net = parts_net(Server(drops=[15_000, 0, 0]))
    get_it(both, tmp_path, net)
    assert net.asked[-2:] == [(PARTS[1], 3000), (PARTS[2], 0)]


def test_a_break_in_the_middle_of_a_part(both, tmp_path):
    net = parts_net(OSError("down"), p1=Server(PIECES[1], drops=[99_999, 700, 5]))
    get_it(both, tmp_path, net)
    assert [o for u, o in net.asked if u == PARTS[1]] == [0, 0, 700, 705]


def test_a_part_that_cannot_resume_starts_that_part_over(both, tmp_path):
    net = parts_net(OSError("down"), p1=Server(PIECES[1], drops=[99_999, 700], ranges=False))
    get_it(both, tmp_path, net)
    assert [u for u, _o in net.asked].count(PARTS[0]) == 2


def test_stopped_in_a_part_and_started_again_later(both, tmp_path):
    down = parts_net(OSError("down"), p1=Server(PIECES[1], drops=[99_999, 700] + [0] * 9))
    with pytest.raises(r.ReleaseError, match="From the Internet Archive: .*From GitHub: .*go on where it stopped"):
        get_it(both, tmp_path, down)
    assert (tmp_path / (both.iso_name + ".part")).read_bytes() == ISO[:12_700]
    net = parts_net(OSError("down"))
    get_it(both, tmp_path, net)
    assert (PARTS[1], 700) in net.asked


def test_a_stalled_archive_is_left(both, tmp_path, monkeypatch):
    monkeypatch.setattr(r, "STALL_SECONDS", 0)
    monkeypatch.setattr(r, "CHUNK", 1000)
    net = parts_net(Server())
    assert get_it(both, tmp_path, net) == ["the Internet Archive", "GitHub"]
    alone = replace(both, github=())  # slow is better than nothing
    assert get_it(alone, tmp_path / "2", parts_net(Server())) == ["the Internet Archive"]


def test_a_damaged_copy_on_the_archive(both, tmp_path):
    assert get_it(both, tmp_path, parts_net(Server(b"X" + ISO[1:]))) == ["the Internet Archive", "GitHub"]


def test_parts_with_the_wrong_size(both, tmp_path):
    with pytest.raises(r.ReleaseError, match="parts on the server aren't"):
        get_it(both, tmp_path, parts_net(OSError("down"), p2=Server(PIECES[2] + b"x")))


def test_one_github_address_is_the_whole_iso(tmp_path, monkeypatch):
    whole = f"{DL}/iso-b001/kittylinux-b001-deck-x86_64.iso"
    deck = r.get_release("latest", fake_get(listing(entry("deck", github=[whole]))))
    assert get_it(deck, tmp_path, Net({ARCHIVE: r.urllib.error.HTTPError(ARCHIVE, 404, "", {}, None),
                                       whole: Server()})) == ["the Internet Archive", "GitHub"]


@pytest.mark.parametrize("github", [
    "x", [], [1], [ARCHIVE], [PARTS[0]], [PARTS[1], PARTS[0]], [PARTS[0], PARTS[2]],
    [PARTS[0], "https://example.com/kittylinux-b001-deck-x86_64.iso.002"]])
def test_an_odd_github_field_is_ignored(github):
    (deck,) = r.newest_editions(fake_get(listing(entry("deck", github=github))))
    assert deck.github == () and [name for name, _urls in deck.sources] == ["the Internet Archive"]


def test_github_alone_is_enough():
    (deck,) = r.newest_editions(fake_get(listing(entry("deck", url=None, github=PARTS))))
    assert deck.sources == [("GitHub", tuple(PARTS))]


def test_github_release_with_an_iso_in_parts(tmp_path):
    data = rel("iso-b002", iso=False)
    names = [f"kittylinux-b002-x86_64.iso.{n:03d}" for n in (1, 2, 3)]
    data["assets"] += [{"name": n, "size": len(p), "browser_download_url": f"{DL}/{n}"}
                       for n, p in zip(names, PIECES, strict=True)]
    (b002,) = r.newest_editions(fake_get(api_list=[data]))
    assert (b002.iso_size, b002.sources) == (len(ISO), [("GitHub", tuple(f"{DL}/{n}" for n in names))])
    data["assets"] = [a for a in data["assets"] if not a["name"].endswith(".002")]
    assert r.parse_editions(data) == []

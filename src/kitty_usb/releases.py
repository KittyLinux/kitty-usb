# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""KittyLinux ISOs: the editions of the newest version, and older releases on GitHub.

The website's downloads.json says what the newest version is and where its editions are: on the
Internet Archive, with a copy on GitHub that may be in parts. Without it, GitHub releases are used
(tags like iso-b001; the first ones are iso-YYYY.MM.DD).
"""

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass

from kitty_usb import __version__
from kitty_usb.checksum import (
    HEX_RE,
    KITTY_ISO_RE,
    KITTY_VERSION,
    Cancelled,
    ChecksumError,
    expected_for,
    sha256_file,
)
from kitty_usb.image import ImageError, image_size

OWNER_REPO = "KittyLinux/kittylinux"
API = f"https://api.github.com/repos/{OWNER_REPO}"
RELEASES_PAGE = f"https://github.com/{OWNER_REPO}/releases"
LIST_URL = "https://kittylinux.github.io/kittylinux/downloads.json"
STANDARD = "standard"  # a KittyLinux ISO without an edition in its name, like b001's
# The order for GitHub releases; the website's list has its own. New editions go last.
EDITION_ORDER = (STANDARD, "plasma", "xfce", "text", "nvidia", "amd", "deck", "cinema", "server")
EDITION_NAMES = {"plasma": "KDE Plasma", "nvidia": "NVIDIA", "amd": "AMD"}  # others: the id with a capital letter
EDITION_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
TAG_RE = re.compile(rf"^iso-({KITTY_VERSION})$")
USER_AGENT = f"kitty-usb/{__version__}"
CHUNK = 1024 * 1024
MAX_FAILURES = 5  # downloads: tries in a row without getting any data
SWITCH_FAILURES = 2  # the same, while there is another source to use
STALL_SECONDS, STALL_BYTES = 30, 1_000_000  # slower than this means: use the other source


class ReleaseError(Exception):
    pass


class SourceFailed(ReleaseError):
    """One download source doesn't work; another one may."""


@dataclass
class Release:
    tag: str
    date: str  # YYYY-MM-DD: from a dated tag, else the day it was published
    name: str
    published: str
    prerelease: bool
    iso_name: str
    iso_url: str
    iso_size: int
    sha256_url: str
    page: str
    edition: str = STANDARD
    edition_name: str = "Standard"
    about: str = ""
    sha256: str = ""  # from downloads.json; GitHub releases have a .sha256 file instead
    github: tuple = ()  # the same ISO on GitHub: one address, or its parts in order

    @property
    def sources(self):
        """[(name, addresses)] to download from, best first. Several addresses are parts of one ISO."""
        found = [(source_name(self.iso_url), (self.iso_url,))] if self.iso_url else []
        if self.github:
            found.append(("GitHub", tuple(self.github)))
        return found

    @property
    def version(self):
        """The tag without iso-: b001 or 2026.12.17."""
        return self.tag.removeprefix("iso-")

    @property
    def sort_key(self):
        """Oldest first: dated releases, then a001 < b001 < r001 (plain text order in both groups)."""
        return (self.version[0] in "abr", self.version)

    def to_json(self):
        return asdict(self)


def allowed_url(url, redirect=False):
    """ISOs only come over https from the Internet Archive or GitHub, also after a redirect."""
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except (ValueError, AttributeError, TypeError):
        return False
    if parts.scheme != "https" or port not in (None, 443) or parts.username is not None:
        return False
    return (host in ("archive.org", "github.com") or host.endswith(".archive.org")
            or (redirect and host.endswith(".githubusercontent.com")))


def source_name(url):
    return "GitHub" if (urllib.parse.urlsplit(url).hostname or "") == "github.com" else "the Internet Archive"


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl, redirect=True):
            raise SourceFailed(f"The download was sent to an address KittyUSB doesn't trust: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_download(url, offset=0):
    """Opens an ISO download, from byte `offset` on if the server can do that."""
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    return urllib.request.build_opener(_CheckedRedirects).open(
        urllib.request.Request(url, headers=headers), timeout=30)


def http_get(url, timeout=30):
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as err:
        if err.code == 403:
            raise ReleaseError("GitHub refused the request (rate limit?). Try again in an hour.") from err
        if err.code == 404:
            raise ReleaseError(f"Not found: {url}") from err
        raise ReleaseError(f"The server answered HTTP {err.code} for {url}") from err
    except (urllib.error.URLError, OSError) as err:
        reason = getattr(err, "reason", err)
        raise ReleaseError(f"Can't reach {urllib.parse.urlsplit(url).hostname} ({reason}). Are you online?") from err


def _get_json(url, get=http_get):
    try:
        return json.loads(get(url))
    except ValueError as err:
        raise ReleaseError(f"The server sent something that isn't JSON for {url}") from err


def _text(value, limit=100):
    """Text from the internet, safe to print in a terminal."""
    return "".join(ch for ch in value if ch.isprintable())[:limit].strip() if isinstance(value, str) else ""


def _edition_name(edition):
    return EDITION_NAMES.get(edition) or edition.replace("-", " ").capitalize()


def _github_copy(urls, iso_name):
    """The addresses in a "github" field when they're all fine and in order, else ()."""
    if not isinstance(urls, list) or not 0 < len(urls) < 1000:
        return ()
    names = [iso_name] if len(urls) == 1 else [f"{iso_name}.{n:03d}" for n in range(1, len(urls) + 1)]
    for url, name in zip(urls, names, strict=True):
        if not isinstance(url, str) or not allowed_url(url) or source_name(url) != "GitHub":
            return ()
        if urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1] != name:
            return ()
    return tuple(urls)


def parse_list(data):
    """The editions in downloads.json. Entries that are incomplete or odd are left out."""
    if not isinstance(data, dict) or not isinstance(data.get("editions"), list):
        return []
    version = data.get("version")
    if not isinstance(version, str) or not re.fullmatch(KITTY_VERSION, version):
        return []
    editions = {}
    for e in data["editions"]:
        if not isinstance(e, dict):
            continue
        key, iso, size, sha, url = (e.get(k) for k in ("id", "iso", "size", "sha256", "url"))
        if not all(isinstance(v, str) for v in (key, iso, sha)) or type(size) is not int or size <= 0:
            continue
        name = KITTY_ISO_RE.match(iso)  # also keeps folders like ../ out of the file name
        if (not EDITION_RE.fullmatch(key) or key in editions or not name or name.group(1) != version
                or not HEX_RE.match(sha)):
            continue
        url, github = url if allowed_url(url) else "", _github_copy(e.get("github"), iso)
        if not url and not github:
            continue
        editions[key] = Release(
            tag=f"iso-{version}", date=_text(data.get("date"), 10), name=f"KittyLinux {version}",
            published=_text(data.get("date"), 10), prerelease=False, iso_name=iso, iso_url=url, iso_size=size,
            sha256_url="", page=f"{RELEASES_PAGE}/tag/iso-{version}", edition=key,
            edition_name=_text(e.get("name"), 30) or _edition_name(key), about=_text(e.get("about")),
            sha256=sha.lower(), github=github)
    return list(editions.values())


def listed_editions(get=http_get):
    return parse_list(_get_json(LIST_URL, lambda url: get(url, timeout=10)))


def parse_editions(data):
    """Every ISO of one GitHub API release object as a Release; [] if it isn't an ISO release."""
    m = TAG_RE.match(data.get("tag_name") or "")
    if not m or data.get("draft"):
        return []
    assets = {a.get("name"): a for a in data.get("assets") or []}
    version, published = m.group(1), data.get("published_at") or ""
    editions = []
    whole = {n for n in assets if n and n.endswith(".iso")}
    in_parts = {n[:-4] for n in assets if n and n.endswith(".iso.001")} - whole
    for iso_name in sorted(whole | in_parts):
        name = KITTY_ISO_RE.match(iso_name)
        if not name or name.group(1) != version:
            continue
        pieces = [assets[iso_name]] if iso_name in whole else []
        while not pieces or iso_name in in_parts and f"{iso_name}.{len(pieces) + 1:03d}" in assets:
            pieces.append(assets[f"{iso_name}.{len(pieces) + 1:03d}"])
        if iso_name in in_parts and len(pieces) != sum(bool(re.fullmatch(re.escape(iso_name) + r"\.[0-9]{3}", n or ""))
                                                       for n in assets):
            continue  # a part in the middle is missing
        urls = tuple(a.get("browser_download_url", "") for a in pieces)
        sha = assets.get(iso_name + ".sha256")
        edition = name.group(2) or STANDARD
        editions.append(Release(
            tag=data["tag_name"], date=version.replace(".", "-") if "." in version else published[:10],
            name=data.get("name") or data["tag_name"], published=published,
            prerelease=bool(data.get("prerelease")), iso_name=iso_name,
            iso_url=urls[0] if iso_name in whole else "", github=() if iso_name in whole else urls,
            iso_size=sum(int(a.get("size") or 0) for a in pieces),
            sha256_url=sha.get("browser_download_url", "") if sha else "",
            page=data.get("html_url") or f"{RELEASES_PAGE}/tag/{data['tag_name']}",
            edition=edition, edition_name=_edition_name(edition)))
    return sorted(editions, key=lambda e: (
        EDITION_ORDER.index(e.edition) if e.edition in EDITION_ORDER else len(EDITION_ORDER), e.edition))


def parse_release(data):
    """The first ISO of one GitHub API release object, or None."""
    editions = parse_editions(data)
    return editions[0] if editions else None


def _github_releases(include_prereleases=False, get=http_get):
    """The editions of every GitHub release, newest release first."""
    data = _get_json(f"{API}/releases?per_page=100", get)
    if not isinstance(data, list):
        raise ReleaseError("Unexpected answer from the GitHub API.")
    found = [e for e in map(parse_editions, data) if e and (include_prereleases or not e[0].prerelease)]
    return sorted(found, key=lambda e: e[0].sort_key, reverse=True)


def list_releases(include_prereleases=False, get=http_get):
    """KittyLinux ISO releases on GitHub, newest first."""
    return [editions[0] for editions in _github_releases(include_prereleases, get)]


def newest_editions(get=http_get):
    """The editions of the newest KittyLinux: from the website's list, else from GitHub."""
    try:
        editions = listed_editions(get)
    except ReleaseError:
        editions = []
    if editions:
        return editions
    releases = _github_releases(get=get)
    if not releases:
        raise ReleaseError(f"No KittyLinux ISO release found at {RELEASES_PAGE}")
    return releases[0]


def pick_edition(editions, edition=None):
    """The edition with this id; without one, the first."""
    if not edition:
        return editions[0]
    for e in editions:
        if e.edition == edition:
            return e
    raise ReleaseError(f"KittyLinux {editions[0].version} has no '{edition}' edition. "
                       f"There is: {', '.join(e.edition for e in editions)}.")


def release_editions(tag, get=http_get):
    """The editions of one version, by tag."""
    if not TAG_RE.match(tag):
        raise ReleaseError(f"'{tag}' is not a release. Use 'latest' or a tag like iso-b001 or iso-2026.12.17.")
    try:
        editions = listed_editions(get)
    except ReleaseError:
        editions = []
    if editions and editions[0].tag == tag:
        return editions
    editions = parse_editions(_get_json(f"{API}/releases/tags/{tag}", get))
    if not editions:
        raise ReleaseError(f"Release {tag} has no ISO.")
    return editions


def get_release(which="latest", get=http_get, edition=None):
    """'latest' or a tag like iso-b001 or iso-2026.12.17, and an edition id like deck."""
    editions = newest_editions(get) if which in ("latest", "", None) else release_editions(which, get)
    return pick_edition(editions, edition)


def release_checksum(release, get=http_get):
    if release.sha256:
        return release.sha256
    if not release.sha256_url:
        raise ReleaseError(f"Release {release.tag} has no {release.iso_name}.sha256 file.")
    try:
        return expected_for(get(release.sha256_url).decode("utf-8", "replace"), release.iso_name)
    except ChecksumError as err:
        raise ReleaseError(f"Release {release.tag}: {err}") from err


def fetch_release_checksum(tag, iso_name, get=http_get):
    """The published SHA-256 for iso_name in release `tag` (used by checksum.verify_image)."""
    editions = release_editions(tag, get)
    for release in editions:
        if release.iso_name == iso_name:
            return release_checksum(release, get)
    raise ReleaseError(f"Release {tag} has {', '.join(e.iso_name for e in editions)}, not {iso_name}.")


def _pause(seconds, cancel):
    if cancel is None:
        time.sleep(seconds)
    elif cancel.wait(seconds):
        raise Cancelled()


def _resumes_at(response, offset):
    """True when the server really continues at `offset` instead of starting over."""
    return (getattr(response, "status", 200) == 206
            and (response.headers.get("Content-Range") or "").startswith(f"bytes {offset}-"))


class _Download:
    """One ISO on its way into a .part file, from any number of sources.

    `done` bytes are in the file and `hash` is their SHA-256. Every source has the same bytes,
    so another source, or a later run, can go on from there.
    """

    def __init__(self, release, out, progress, cancel, opener):
        self.total, self.out, self.progress, self.cancel, self.opener = (
            release.iso_size, out, progress, cancel, opener)
        size = out.seek(0, os.SEEK_END)
        self.keep(size if size <= self.total else 0)
        self.resumed = self.done > 0

    def check_cancel(self):
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled()

    def keep(self, size):
        """Cuts the file to its first `size` bytes and hashes those again."""
        self.out.truncate(size)
        self.out.seek(0)
        self.hash, self.done = hashlib.sha256(), 0
        while chunk := self.out.read(CHUNK):
            self.check_cancel()
            self.hash.update(chunk)
            self.done += len(chunk)

    def run(self, sources, on_source):
        """Tries the sources in order until the file is complete; returns its SHA-256."""
        problems = []
        for i, (name, urls) in enumerate(sources):
            if on_source:
                on_source(name, problems[-1][1] if problems else "")
            try:
                self.from_source(urls, last=i == len(sources) - 1)
                return self.hash.hexdigest()
            except SourceFailed as err:
                problems.append((name, str(err)))
        text = problems[0][1] if len(problems) == 1 else " ".join(f"From {name}: {t}" for name, t in problems)
        again = " Start it again to go on where it stopped." if self.done else ""
        raise ReleaseError(f"The download didn't work. {text}{again}")

    def from_source(self, urls, last):
        sizes = [self.total] if len(urls) == 1 else [self.size_of(url, last) for url in urls]
        if sum(sizes) != self.total:
            raise SourceFailed(f"The parts on the server aren't {self.total} bytes together, as they should be.")
        start = 0
        for url, size in zip(urls, sizes, strict=True):
            if self.done < start + size:
                self.piece(url, start, size, last)
            start += size

    def size_of(self, url, last):
        failures = 0
        while True:
            self.check_cancel()
            try:
                with self.opener(url, 0) as response:
                    size = response.headers.get("Content-Length") or ""
                    if not size.isdigit():
                        raise SourceFailed("The server doesn't say how big the parts are.")
                    return int(size)
            except (OSError, http.client.HTTPException) as err:
                failures = self.failed(err, failures, last)

    def failed(self, err, failures, last):
        """Decides about a broken connection: raise SourceFailed, or wait and return the new count."""
        if isinstance(err, urllib.error.HTTPError):
            if err.code == 416:
                raise SourceFailed("The file on the server is smaller than it should be.") from err
            if err.code < 500 and err.code != 429:
                raise SourceFailed(f"The server answered HTTP {err.code}.") from err
            problem = f"the server answered HTTP {err.code}"
        else:
            problem = getattr(err, "reason", None) or err
        failures += 1
        if failures >= (MAX_FAILURES if last else SWITCH_FAILURES):
            problem = str(problem).rstrip(".")
            raise SourceFailed(f"{problem[:1].upper()}{problem[1:]}.") from err
        _pause(min(2 ** failures, 15), self.cancel)
        return failures

    def piece(self, url, start, size, last):
        """Downloads one address: bytes `start` to `start + size` of the ISO."""
        end, failures, restarts = start + size, 0, 0
        while self.done < end:
            before = self.done
            try:
                offset = self.done - start
                with self.opener(url, offset) as response:
                    if offset and not _resumes_at(response, offset):
                        restarts += 1
                        if restarts > 2:
                            raise SourceFailed("The connection keeps breaking, and this server can't go on "
                                               "where it stopped. Try again later.")
                        self.keep(start)
                        before = start
                    length = response.headers.get("Content-Length") or ""
                    if length.isdigit() and int(length) != end - self.done:
                        raise SourceFailed(f"The file on the server isn't {size} bytes, as it should be.")
                    self.receive(response, start, end, last)
                err = OSError("the connection was closed")
            except (OSError, http.client.HTTPException) as e:
                err = e
            if self.done >= end:
                return
            self.resumed = self.resumed or self.done > 0
            failures = self.failed(err, 0 if self.done > before else failures, last)

    def receive(self, response, start, end, last):
        since, got = time.monotonic(), 0
        while chunk := response.read1(CHUNK):
            self.check_cancel()
            if self.done + len(chunk) > end:
                self.keep(start)
                raise SourceFailed("The server sent more than it should.")
            try:
                self.out.write(chunk)
            except OSError as err:
                raise ReleaseError(f"Can't save the download: {err.strerror}") from err
            self.hash.update(chunk)
            self.done += len(chunk)
            got += len(chunk)
            if self.progress:
                self.progress(self.done, self.total)
            if not last and self.done < end and time.monotonic() - since >= STALL_SECONDS:
                if got < STALL_BYTES:
                    raise SourceFailed("It's too slow.")
                since, got = time.monotonic(), 0


def download(release, dest_dir, progress=None, cancel=None, get=http_get, opener=open_download, on_source=None):
    """Downloads the release ISO into dest_dir and checks its size and checksum.

    Writes <iso>.part first and renames it only after the checksum matched; also
    saves <iso>.sha256. An existing file with the right checksum is reused, and a
    .part file from a stopped download is continued.
    progress(done, total) during the download; on_source(name, problem) when a source is
    used, with what was wrong with the one before; returns the ISO path.
    """
    sources = release.sources
    for _name, urls in sources:
        for url in urls:
            if not allowed_url(url):
                raise ReleaseError(f"KittyUSB doesn't download from {url}")
    if not sources:
        raise ReleaseError(f"There's no download address for {release.iso_name}.")
    os.makedirs(dest_dir, exist_ok=True)
    expected = release_checksum(release, get)
    target = os.path.join(dest_dir, release.iso_name)
    with open(target + ".sha256", "w", encoding="utf-8") as f:
        f.write(f"{expected}  {release.iso_name}\n")

    if os.path.isfile(target) and os.path.getsize(target) == release.iso_size:
        if sha256_file(target, progress, cancel) == expected:
            return target

    part = target + ".part"
    for _ in range(2):
        try:
            with open(part, "ab+") as out:
                job = _Download(release, out, progress, cancel, opener)
                actual = job.run(sources, on_source)
        finally:
            if os.path.exists(part) and not os.path.getsize(part):
                os.remove(part)
        if actual == expected:
            os.replace(part, target)
            return target
        os.remove(part)
        if not job.resumed and len(sources) == 1:
            break
        # Once more from the start: the first bytes may be from another file, or one source has a bad copy
        sources = sources[1:] + sources[:1]
    raise ChecksumError(
        f"The download is damaged: SHA-256 {actual} does not match the release ({expected}). "
        "Nothing was kept; try again.")


def local_isos(folders):
    """ISO files in the given folders: [(path, size)], newest first. One in parts is named by its first part."""
    found = {}
    for folder in folders:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if entry.name.lower().endswith((".iso", ".iso.001")) and entry.is_file():
                path = os.path.realpath(entry.path)
                try:
                    found[path] = (entry.stat().st_mtime, image_size(path))
                except (ImageError, OSError):
                    continue  # a part is missing
    return [(p, size) for p, (_mtime, size) in sorted(found.items(), key=lambda kv: kv[1][0], reverse=True)]

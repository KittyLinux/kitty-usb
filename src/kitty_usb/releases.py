# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""KittyLinux ISO releases on GitHub (tags like iso-b001; the first ones are iso-YYYY.MM.DD)."""

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from kitty_usb import __version__
from kitty_usb.checksum import KITTY_VERSION, Cancelled, ChecksumError, expected_for, sha256_file

OWNER_REPO = "KittyLinux/kittylinux"
API = f"https://api.github.com/repos/{OWNER_REPO}"
RELEASES_PAGE = f"https://github.com/{OWNER_REPO}/releases"
TAG_RE = re.compile(rf"^iso-({KITTY_VERSION})$")
USER_AGENT = f"kitty-usb/{__version__}"
CHUNK = 1024 * 1024


class ReleaseError(Exception):
    pass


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
            raise ReleaseError(f"Not found on GitHub: {url}") from err
        raise ReleaseError(f"GitHub answered HTTP {err.code} for {url}") from err
    except (urllib.error.URLError, OSError) as err:
        reason = getattr(err, "reason", err)
        raise ReleaseError(f"Can't reach GitHub ({reason}). Are you online?") from err


def _get_json(url, get=http_get):
    try:
        return json.loads(get(url))
    except ValueError as err:
        raise ReleaseError(f"GitHub sent something that isn't JSON for {url}") from err


def parse_release(data):
    """A Release from one GitHub API release object, or None if it isn't a usable ISO release."""
    m = TAG_RE.match(data.get("tag_name") or "")
    if not m or data.get("draft"):
        return None
    assets = {a.get("name"): a for a in data.get("assets") or []}
    isos = sorted(n for n in assets if n and n.endswith(".iso"))
    if not isos:
        return None
    iso = assets[isos[0]]
    sha = assets.get(isos[0] + ".sha256")
    version, published = m.group(1), data.get("published_at") or ""
    return Release(
        tag=data["tag_name"], date=version.replace(".", "-") if "." in version else published[:10],
        name=data.get("name") or data["tag_name"], published=published, prerelease=bool(data.get("prerelease")),
        iso_name=iso["name"], iso_url=iso.get("browser_download_url", ""), iso_size=int(iso.get("size") or 0),
        sha256_url=sha.get("browser_download_url", "") if sha else "",
        page=data.get("html_url") or f"{RELEASES_PAGE}/tag/{data['tag_name']}",
    )


def list_releases(include_prereleases=False, get=http_get):
    """KittyLinux ISO releases, newest first."""
    data = _get_json(f"{API}/releases?per_page=100", get)
    if not isinstance(data, list):
        raise ReleaseError("Unexpected answer from the GitHub API.")
    releases = [r for r in map(parse_release, data) if r and (include_prereleases or not r.prerelease)]
    releases.sort(key=lambda r: r.sort_key, reverse=True)
    return releases


def get_release(which="latest", get=http_get):
    """'latest' or a tag like iso-b001 or iso-2026.12.17."""
    if which in ("latest", "", None):
        releases = list_releases(get=get)
        if not releases:
            raise ReleaseError(f"No KittyLinux ISO release found at {RELEASES_PAGE}")
        return releases[0]
    if not TAG_RE.match(which):
        raise ReleaseError(f"'{which}' is not a release. Use 'latest' or a tag like iso-b001 or iso-2026.12.17.")
    release = parse_release(_get_json(f"{API}/releases/tags/{which}", get))
    if release is None:
        raise ReleaseError(f"Release {which} has no ISO.")
    return release


def release_checksum(release, get=http_get):
    if not release.sha256_url:
        raise ReleaseError(f"Release {release.tag} has no {release.iso_name}.sha256 file.")
    try:
        return expected_for(get(release.sha256_url).decode("utf-8", "replace"), release.iso_name)
    except ChecksumError as err:
        raise ReleaseError(f"Release {release.tag}: {err}") from err


def fetch_release_checksum(tag, iso_name, get=http_get):
    """The published SHA-256 for iso_name in release `tag` (used by checksum.verify_image)."""
    release = get_release(tag, get)
    if release.iso_name != iso_name:
        raise ReleaseError(f"Release {tag} has {release.iso_name}, not {iso_name}.")
    return release_checksum(release, get)


def download(release, dest_dir, progress=None, cancel=None, get=http_get, opener=None):
    """Downloads the release ISO into dest_dir and checks it against the release checksum.

    Writes <iso>.part first and renames it only after the checksum matched; also
    saves <iso>.sha256. An existing file with the right checksum is reused.
    progress(done, total) during the download; returns the ISO path.
    """
    os.makedirs(dest_dir, exist_ok=True)
    expected = release_checksum(release, get)
    target = os.path.join(dest_dir, release.iso_name)
    with open(target + ".sha256", "w", encoding="utf-8") as f:
        f.write(f"{expected}  {release.iso_name}\n")

    if os.path.isfile(target) and os.path.getsize(target) == release.iso_size:
        if sha256_file(target, progress, cancel) == expected:
            return target

    part = target + ".part"
    opener = opener or (lambda url: urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=60))
    h = hashlib.sha256()
    done = 0
    finished = False
    try:
        with opener(release.iso_url) as response, open(part, "wb") as out:
            total = int(response.headers.get("Content-Length") or release.iso_size or 0)
            while chunk := response.read(CHUNK):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        finished = True
    except (urllib.error.URLError, OSError) as err:
        raise ReleaseError(f"Download failed: {getattr(err, 'reason', err)}") from err
    finally:
        if not finished and os.path.exists(part):
            os.remove(part)
    if h.hexdigest() != expected:
        os.remove(part)
        raise ChecksumError(
            f"The download is damaged: SHA-256 {h.hexdigest()} does not match the release ({expected}). "
            "Nothing was kept; try again.")
    os.replace(part, target)
    return target


def local_isos(folders):
    """ISO files in the given folders: [(path, size)], newest first."""
    found = {}
    for folder in folders:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if entry.name.lower().endswith(".iso") and entry.is_file():
                found[os.path.realpath(entry.path)] = entry.stat()
    return [(p, st.st_size) for p, st in sorted(found.items(), key=lambda kv: kv[1].st_mtime, reverse=True)]

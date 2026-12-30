# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Writing an image to a drive, reading it back, and powering the drive off.

The device is opened by udisks2 (OpenForRestore), so KittyUSB itself never runs
as root. Safety checks run again right before writing.
"""

import hashlib
import os
import time
from dataclasses import dataclass

from kitty_usb.checksum import Cancelled
from kitty_usb.drives import DriveNotFound, find_drive
from kitty_usb.image import ImageError, image_size, open_image

CHUNK = 4 * 1024 * 1024
SYNC_EVERY = 64 * 1024 * 1024  # flush often so the progress bar shows what really reached the drive


class FlashError(Exception):
    pass


@dataclass
class FlashResult:
    sha256: str
    bytes_written: int
    verified: bool
    powered_off: bool
    seconds: float
    note: str = ""


def preflight(image, drive):
    """Problems that forbid writing `image` to `drive` ([] when it's fine)."""
    problems = []
    if not drive.eligible:
        problems.append(f"{drive.describe()} can't be used: {drive.refusal}.")
    if not os.path.isfile(image):
        problems.append(f"{image} is not a file.")
        return problems
    try:
        size = image_size(image)
    except ImageError as err:
        return [*problems, str(err)]
    if size == 0:
        problems.append(f"{image} is empty.")
    if drive.size and size > drive.size:
        problems.append(f"The image ({size} bytes) is bigger than the drive ({drive.size} bytes).")
    return problems


def recheck(client, chosen, image, **kwargs):
    """Looks the drive up again just before writing: same drive, still safe. image is None for formatting.

    Guards against the stick being swapped for another one (which may get the same
    /dev/sdX name) between choosing and confirming.
    """
    try:
        current = find_drive(client, chosen.device, image=image, **kwargs)
    except DriveNotFound as err:
        raise FlashError(f"{chosen.device} is gone. Plug the drive in again and choose it again.") from err
    if current.identity() != chosen.identity():
        raise FlashError(f"{chosen.device} is now a different drive ({current.describe()}). Choose it again.")
    if image is None:
        problems = [] if current.eligible else [f"{current.describe()} can't be used: {current.refusal}."]
    else:
        problems = preflight(image, current)
    if problems:
        raise FlashError(" ".join(problems))
    return current


def write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("short write")
        view = view[n:]


def _drop_cache(fd):
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def unmount_all(client, drive):
    """Unmounts every mounted filesystem on the drive (fresh look, the desktop may have automounted)."""
    objects = client.managed_objects()
    for part in drive.partitions:
        fs = objects.get(part.block_path, {}).get("org.freedesktop.UDisks2.Filesystem")
        if fs and fs.get("MountPoints"):
            client.unmount(part.block_path)


def write_image(client, drive, image, progress=None, cancel=None):
    """Raw-writes the image to the whole drive; returns the SHA-256 of what was written."""
    total = image_size(image)
    fd = client.open_for_restore(drive.block_path)
    h = hashlib.sha256()
    done = since_sync = 0
    try:
        with open_image(image) as src:
            while chunk := src.read(CHUNK):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                write_all(fd, chunk)
                h.update(chunk)
                done += len(chunk)
                since_sync += len(chunk)
                if since_sync >= SYNC_EVERY:
                    os.fdatasync(fd)
                    since_sync = 0
                if progress:
                    progress("write", done, total)
        if progress:
            progress("sync", done, total)
        os.fsync(fd)
        _drop_cache(fd)
    finally:
        os.close(fd)
    if done != total:
        raise FlashError(f"The image changed while writing ({done} of {total} bytes).")
    return h.hexdigest()


def read_back(client, drive, length, progress=None, cancel=None):
    """SHA-256 of the first `length` bytes of the drive, read from the device (not the page cache)."""
    fd = client.open_for_backup(drive.block_path)
    h = hashlib.sha256()
    done = 0
    try:
        _drop_cache(fd)
        while done < length:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            chunk = os.read(fd, min(CHUNK, length - done))
            if not chunk:
                raise FlashError(f"The drive ended after {done} bytes while reading it back.")
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress("verify", done, length)
    finally:
        os.close(fd)
    return h.hexdigest()


def flash(client, drive, image, progress=None, cancel=None, verify=True, power_off=True, **find_kwargs):
    """Unmount → write → read back and compare → unmount → power off.

    progress(phase, done, total) with phase in prepare, write, sync, verify, finish.
    Raises FlashError, Cancelled or udisks.UDisksError.
    """
    started = time.monotonic()
    if progress:
        progress("prepare", 0, 1)
    drive = recheck(client, drive, image, **find_kwargs)
    unmount_all(client, drive)

    written = write_image(client, drive, image, progress, cancel)
    size = image_size(image)

    verified = False
    if verify:
        read = read_back(client, drive, size, progress, cancel)
        if read != written:
            raise FlashError(
                "Verification failed: what's on the drive differs from the image. "
                "The drive may be faulty or fake; try another one.")
        verified = True

    if progress:
        progress("finish", 0, 1)
    powered_off, note = False, ""
    try:
        client.rescan(drive.block_path)
    except Exception:  # only a hint to the kernel; never fail a good write over it
        pass
    if power_off:
        try:
            time.sleep(1)  # let udev settle; the desktop may automount the new partitions
            refreshed = find_drive(client, drive.device, **find_kwargs)
            unmount_all(client, refreshed)
            if drive.can_power_off:
                client.power_off(drive.object_path)
                powered_off = True
            elif drive.ejectable:
                client.eject(drive.object_path)
                powered_off = True
        except Exception as err:
            note = f"Couldn't power the drive off ({err}). It's written; eject it from your file manager."
    return FlashResult(written, size, verified, powered_off, time.monotonic() - started, note)

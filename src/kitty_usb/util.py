# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Small helpers shared by the CLI and the GUI."""

import os


def human_size(n):
    """Size in decimal units, the way drives are sold (a 16 GB stick shows as 16 GB)."""
    n = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def human_rate(bytes_per_sec):
    return f"{human_size(bytes_per_sec)}/s"


def human_eta(seconds):
    if seconds is None or seconds < 0:
        return "…"
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    if seconds >= 60:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds} s"


def download_dir():
    """The user's XDG download folder, or ~/Downloads."""
    path = None
    config = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "user-dirs.dirs")
    try:
        with open(config, encoding="utf-8") as f:
            for line in f:
                if line.startswith("XDG_DOWNLOAD_DIR="):
                    path = line.split("=", 1)[1].strip().strip('"').replace("$HOME", os.path.expanduser("~"))
    except OSError:
        pass
    return path or os.path.expanduser("~/Downloads")


def zstr(value):
    """udisks2 byte strings ('ay') come NUL-terminated, as bytes or a list of ints."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return bytes(value).rstrip(b"\0").decode("utf-8", "surrogateescape")

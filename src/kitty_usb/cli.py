# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""kitty-usb command line. With no options it opens the GUI."""

import argparse
import json
import os
import sys
import time

from kitty_usb import __version__
from kitty_usb.checksum import Cancelled, ChecksumError, verify_image
from kitty_usb.drives import DriveNotFound, find_drive, list_drives
from kitty_usb.flash import FlashError, flash, preflight
from kitty_usb.format import (
    FILESYSTEMS,
    available_filesystems,
    clean_label,
    describe_format,
    format_drive,
    format_problems,
    pick_filesystem,
)
from kitty_usb.image import ImageError, image_name, image_size
from kitty_usb.releases import (
    RELEASES_PAGE,
    ReleaseError,
    download,
    get_release,
    list_releases,
    local_isos,
    newest_editions,
)
from kitty_usb.udisks import UDisksError
from kitty_usb.util import download_dir, human_eta, human_rate, human_size

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_CHECKSUM, EXIT_CANCELLED = 0, 1, 2, 3, 130

PINK, CYAN, RED, YELLOW, GREEN, BOLD, DIM, RESET = (
    "\033[38;2;255;95;175m", "\033[38;2;62;198;224m", "\033[31m", "\033[33m", "\033[32m", "\033[1m", "\033[2m",
    "\033[0m")


def _color_on(stream=sys.stdout):
    return stream.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"


BANNER = r"""
 _  ___ _   _         _   _ ____  ____
| |/ (_) |_| |_ _   _| | | / ___|| __ )
| ' /| | __| __| | | | | | \___ \|  _ \
| . \| | |_| |_| |_| | |_| |___) | |_) |
|_|\_\_|\__|\__|\__, |\___/|____/|____/
                |___/
"""[1:]


def render_banner(color):
    """The KittyUSB start-up banner: pink when color is on, plain text otherwise."""
    tagline = f"v{__version__} · make a bootable KittyLinux USB drive"
    if not color:
        return f"{BANNER}{tagline}\n"
    art = "".join(f"{PINK}{BOLD}{line}{RESET}\n" for line in BANNER.splitlines())
    return f"{art}{DIM}{tagline}{RESET}\n"


def banner_wanted(args, stream=sys.stdout):
    """Only for people at a terminal: never with --json, or when output goes to a pipe or file."""
    return not args.json and stream.isatty()


def print_banner(args, stream=sys.stdout):
    if banner_wanted(args, stream):
        stream.write(render_banner(_color_on(stream)) + "\n")
        stream.flush()


def c(text, color, stream=sys.stdout):
    return f"{color}{text}{RESET}" if _color_on(stream) else text


def err(message):
    print(c("Error: ", RED + BOLD, sys.stderr) + message, file=sys.stderr)


def warn(message):
    print(c("Warning: ", YELLOW + BOLD, sys.stderr) + message, file=sys.stderr)


class Progress:
    """One self-updating line: label, percent, speed and time left."""

    def __init__(self, label):
        self.label = label
        self.start = time.monotonic()
        self.first = None  # a continued download doesn't start at 0
        self.last = 0.0
        self.tty = sys.stderr.isatty()
        self.shown = -1

    def __call__(self, done, total):
        now = time.monotonic()
        if done < total and now - self.last < 0.25:
            return
        self.last = now
        pct = 100 * done / total if total else 100
        self.first = done if self.first is None or done < self.first else self.first
        rate = (done - self.first) / max(now - self.start, 1e-6)
        eta = (total - done) / rate if rate and total else None
        if self.tty:
            width = 28
            fill = int(width * pct / 100)
            bar = c("█" * fill, PINK, sys.stderr) + c("░" * (width - fill), DIM, sys.stderr)
            sys.stderr.write(f"\r{self.label:<10} {bar} {pct:5.1f}%  {human_size(done)} of {human_size(total)}"
                             f"  {human_rate(rate)}  {human_eta(eta)} left \033[K")
            sys.stderr.flush()
        elif int(pct) // 10 != self.shown:  # plain logs: one line per 10 %
            self.shown = int(pct) // 10
            print(f"{self.label}: {pct:.0f}%", file=sys.stderr)

    def done(self, message=""):
        if self.tty:
            sys.stderr.write("\r\033[K")
        elapsed = time.monotonic() - self.start
        print(f"{self.label:<10} {message or 'done'} ({human_eta(elapsed)})", file=sys.stderr)


# ---- commands

def udisks_client():
    from kitty_usb.udisks import UDisksClient

    return UDisksClient()


def cmd_list_drives(args):
    drives = list_drives(udisks_client(), include_refused=args.all, allow_fixed=args.allow_fixed)
    if args.json:
        print(json.dumps([d.to_json() for d in drives], indent=2))
        return EXIT_OK
    if not drives:
        print("No USB drives found. Plug one in (kitty-usb --list-drives --all shows every disk and why it's hidden).")
        return EXIT_OK
    for d in drives:
        mark = c("●", CYAN) if d.eligible else c("✕", DIM)
        line = f"{mark} {d.device:<14} {human_size(d.size):>9}  {d.name}"
        if d.bus:
            line += c(f"  [{d.bus}]", DIM)
        if d.mountpoints:
            line += c(f"  mounted: {', '.join(d.mountpoints)}", DIM)
        if not d.eligible:
            line += "  " + c(f"hidden: {d.refusal}", YELLOW)
        print(line)
    return EXIT_OK


def cmd_list_isos(args):
    folders = [download_dir(), os.getcwd()]
    local = local_isos(folders)
    editions, remote, problem = [], [], None
    try:
        editions = newest_editions()
        remote = list_releases()
    except ReleaseError as e:
        problem = str(e)
    if args.json:
        print(json.dumps({
            "editions": [e.to_json() for e in editions],
            "releases": [r.to_json() for r in remote],
            "local": [{"path": p, "size": s} for p, s in local],
            "error": problem,
        }, indent=2))
        return EXIT_OK if not problem else EXIT_ERROR
    if editions:
        print(c(f"KittyLinux {editions[0].version}, the newest", BOLD))
        for e in editions:
            about = c(f"  {e.about}", DIM) if e.about else ""
            print(f"  {e.edition:<10} {human_size(e.iso_size):>7}  {e.edition_name}{about}")
        print()
    print(c("KittyLinux releases on GitHub", BOLD) + c(f"  ({RELEASES_PAGE})", DIM))
    if problem:
        warn(problem)
    elif not remote:
        print("  none yet")
    for r in remote:
        print(f"  {r.tag:<16} {r.iso_name}  {human_size(r.iso_size)}")
    print(c("\nISO files on this computer", BOLD) + c(f"  ({', '.join(dict.fromkeys(folders))})", DIM))
    if not local:
        print("  none found")
    for path, size in local:
        print(f"  {path}  {human_size(size)}")
    return EXIT_OK if not problem else EXIT_ERROR


def run_verify(path, checksum=None, offline=False, quiet=False):
    """Verifies and prints the outcome; returns the VerifyResult."""
    label = "Checking"
    bar = None if quiet else Progress(label)
    result = verify_image(path, checksum=checksum, check_release=not offline, progress=bar)
    if bar:
        bar.done("checksum computed")
    return result


def print_verify(result):
    print(f"SHA-256  {result.actual}")
    for source, expected in result.expected:
        if expected == result.actual:
            print(c("  ✓ ", GREEN) + f"matches {source}")
        else:
            print(c("  ✕ ", RED) + f"does NOT match {source} ({expected})")
    for note in result.notes:
        print(c("  ! ", YELLOW) + note)
    if result.status == "ok":
        print(c("The image is good.", GREEN + BOLD))
    elif result.status == "mismatch":
        print(c("The image is damaged or not the official file. Don't use it; download it again.", RED + BOLD))
    else:
        print(c("Nothing to compare with: the image can't be checked.", YELLOW + BOLD))


def cmd_verify(args):
    result = run_verify(args.verify, args.checksum, args.offline, quiet=args.json)
    if args.json:
        print(json.dumps(result.to_json(), indent=2))
    else:
        print_verify(result)
    return {"ok": EXIT_OK, "mismatch": EXIT_CHECKSUM}.get(result.status, EXIT_ERROR)


def cmd_download(args):
    release = get_release(args.download, edition=args.edition)
    dest = args.output or download_dir()
    print(f"{c('KittyLinux', PINK + BOLD)} {release.version} {release.edition_name}: "
          f"{release.iso_name} ({human_size(release.iso_size)})")
    print(f"Saving to {dest}")
    bar = Progress("Download")

    def on_source(name, problem):
        if problem:
            sys.stderr.write("\r\033[K" if sys.stderr.isatty() else "")
            print(f"{problem} Using {name} instead.", file=sys.stderr)
        else:
            print(f"From {name}.", file=sys.stderr)

    path = download(release, dest, progress=bar, on_source=on_source)
    bar.done("checksum matches the release")
    print(path)
    args.downloaded = path
    return EXIT_OK


def confirm_device(drive, action, assume_yes):
    """The one place the user agrees to erase a drive: they must type its device path."""
    print()
    print(c("This will ERASE EVERYTHING on:", RED + BOLD))
    print(f"    {c(drive.name, BOLD)}")
    print(f"    {human_size(drive.size)}, {drive.device}" + (f", {drive.bus.upper()}" if drive.bus else ""))
    if drive.mountpoints:
        print(f"    mounted at {', '.join(drive.mountpoints)} (will be unmounted)")
    print(f"and {action}.")
    if assume_yes:
        print(c("--yes given: not asking.", DIM))
        return True
    if not sys.stdin.isatty():
        err("Not asking for confirmation without a terminal. Add --yes if you're sure.")
        return False
    try:
        answer = input(f"\nType {c(drive.device, BOLD)} to confirm, anything else cancels: ").strip()
    except EOFError:
        return False
    return answer == drive.device


def write_action(image):
    return f"write {image_name(image)} ({human_size(image_size(image))}) to it"


def do_flash(image, drive, args):
    bars = {}

    def progress(phase, done, total):
        labels = {"write": "Writing", "verify": "Verifying"}
        if phase in labels:
            bars.setdefault(phase, Progress(labels[phase]))(done, total)
        elif phase == "sync":
            sys.stderr.write("\r\033[K" if sys.stderr.isatty() else "")
            print("Flushing the last data to the drive…", file=sys.stderr)
        elif phase == "prepare":
            print("Asking udisks2 for access (your password may be needed)…", file=sys.stderr)

    try:
        result = flash(udisks_client(), drive, image, progress=progress, verify=not args.no_verify,
                       power_off=not args.no_power_off, allow_fixed=args.allow_fixed)
    except (KeyboardInterrupt, Cancelled):
        print(file=sys.stderr)
        err(f"Cancelled. {drive.device} is only partly written: write it again before using it.")
        return EXIT_CANCELLED
    for bar in bars.values():
        bar.done("done")
    print(c("\n✓ Done.", GREEN + BOLD) + f" Wrote {human_size(result.bytes_written)} in {human_eta(result.seconds)}.")
    if result.verified:
        print("  Read back and verified: the drive matches the image.")
    if result.powered_off:
        print("  The drive is powered off. You can unplug it.")
    elif result.note:
        warn(result.note)
    elif args.no_power_off:
        print("  Eject the drive from your file manager before unplugging it.")
    return EXIT_OK


def check_image_first(image, args):
    """Checksum the image before writing; returns an exit code or None to continue."""
    if args.skip_checksum:
        warn("Skipping the checksum check (--skip-checksum).")
        return None
    result = run_verify(image, args.checksum, args.offline)
    print_verify(result)
    if result.status == "mismatch":
        return EXIT_CHECKSUM
    if result.status == "unknown" and not args.yes:
        if not sys.stdin.isatty():
            err("The image can't be checked. Give --checksum, or --skip-checksum to write it anyway.")
            return EXIT_CHECKSUM
        if input("Write it anyway? [y/N] ").strip().lower() not in ("y", "yes"):
            return EXIT_CANCELLED
    return None


def cmd_flash(args):
    image = args.flash
    if not args.device:
        err("Name the drive with --device /dev/sdX. KittyUSB never picks a drive for you. "
            "See kitty-usb --list-drives.")
        return EXIT_USAGE
    if not os.path.isfile(image):
        err(f"{image} is not a file.")
        return EXIT_ERROR
    client = udisks_client()
    drive = find_drive(client, args.device, image=image, allow_fixed=args.allow_fixed)
    problems = preflight(image, drive)
    if problems:
        for p in problems:
            err(p)
        return EXIT_ERROR
    code = check_image_first(image, args)
    if code is not None:
        return code
    if not confirm_device(drive, write_action(image), args.yes):
        print("Cancelled. Nothing was written.")
        return EXIT_CANCELLED
    return do_flash(image, drive, args)


def do_format(drive, fs, label, args):
    bars = {}

    def progress(phase, done, total):
        if phase == "erase":
            bars.setdefault(phase, Progress("Erasing"))(done, total)
        elif phase == "format":
            sys.stderr.write("\r\033[K" if sys.stderr.isatty() else "")
            print(f"Making the {fs.name} filesystem…", file=sys.stderr)

    try:
        result = format_drive(udisks_client(), drive, fs, label, quick=not args.full, progress=progress,
                              allow_fixed=args.allow_fixed)
    except (KeyboardInterrupt, Cancelled):
        print(file=sys.stderr)
        err(f"Cancelled. {drive.device} may be empty now: format it again before using it.")
        return EXIT_CANCELLED
    print(c("\n✓ Done.", GREEN + BOLD) + f" {result.device} is {result.filesystem}, empty and ready to use.")
    return EXIT_OK


def cmd_format(args):
    if not args.device:
        err("Name the drive with --device /dev/sdX. KittyUSB never picks a drive for you. "
            "See kitty-usb --list-drives.")
        return EXIT_USAGE
    client = udisks_client()
    drive = find_drive(client, args.device, allow_fixed=args.allow_fixed)
    fs = pick_filesystem(client, args.fs, drive.size)
    problems = format_problems(drive, fs)
    if problems:
        for p in problems:
            err(p)
        return EXIT_ERROR
    label = clean_label(fs, args.label)
    if not confirm_device(drive, f"format it as {describe_format(fs, label, not args.full)}", args.yes):
        print("Cancelled. Nothing was erased.")
        return EXIT_CANCELLED
    return do_format(drive, fs, label, args)


def ask(prompt, choices):
    while True:
        try:
            answer = input(prompt).strip().lower()
        except EOFError:
            return None
        if answer in choices:
            return answer
        if answer in ("q", "quit"):
            return None


def ask_drive(image, args):
    print(c("\n2. Choose the USB drive", BOLD))
    client = udisks_client()
    while True:
        drives = list_drives(client, image=image, allow_fixed=args.allow_fixed)
        for i, d in enumerate(drives, 1):
            print(f"  {i}) {d.describe()}")
        if not drives:
            print("  No USB drive found. Plug one in.")
        pick = ask("Number, r to refresh (q quits): ", {str(i) for i in range(1, len(drives) + 1)} | {"r"})
        if pick is None:
            return None
        if pick != "r":
            return drives[int(pick) - 1]


def interactive_format(args):
    drive = ask_drive(None, args)
    if drive is None:
        return EXIT_CANCELLED
    client = udisks_client()
    default = pick_filesystem(client, None, drive.size)
    available = available_filesystems(client)
    print(c("\n3. Choose the file system", BOLD))
    for i, fs in enumerate(available, 1):
        print(f"  {i}) {fs.name}: {fs.hint}" + ("  (suggested)" if fs is default else ""))
    pick = ask("Number (q quits): ", {str(i) for i in range(1, len(available) + 1)})
    if pick is None:
        return EXIT_CANCELLED
    args.device, args.fs = drive.device, available[int(pick) - 1].key
    args.label = input("Name for the drive (empty: none): ")
    return cmd_format(args)


def cmd_interactive(args):
    """kitty-usb --cli: a step-by-step text version of the GUI."""
    if not sys.stdin.isatty():
        err("--cli needs a terminal.")
        return EXIT_USAGE

    # 1. image
    print(c("1. Choose an image", BOLD))
    local = local_isos([download_dir(), os.getcwd()])
    options = ["Download the latest KittyLinux"] + [f"{p} ({human_size(s)})" for p, s in local] + [
        "Another file (type its path)", "No image: only format the drive"]
    for i, text in enumerate(options, 1):
        print(f"  {i}) {text}")
    pick = ask("Number (q quits): ", {str(i) for i in range(1, len(options) + 1)})
    if pick is None:
        return EXIT_CANCELLED
    pick = int(pick)
    if pick == len(options):
        return interactive_format(args)
    if pick == 1:
        editions = newest_editions()
        if len(editions) > 1:
            for i, e in enumerate(editions, 1):
                print(f"  {i}) {e.edition_name}" + (f": {e.about}" if e.about else ""))
            pick = ask("Which edition? (q quits): ", {str(i) for i in range(1, len(editions) + 1)})
            if pick is None:
                return EXIT_CANCELLED
            args.edition = editions[int(pick) - 1].edition
        args.download = "latest"
        args.output = None
        cmd_download(args)
        image = args.downloaded
    elif pick == len(options) - 1:
        image = os.path.expanduser(input("Path to the .iso file: ").strip())
    else:
        image = local[pick - 2][0]
    if not os.path.isfile(image):
        err(f"{image} is not a file.")
        return EXIT_ERROR
    code = check_image_first(image, args)
    if code is not None:
        return code

    # 2. drive
    drive = ask_drive(image, args)
    if drive is None:
        return EXIT_CANCELLED

    # 3. confirm and 4. write
    problems = preflight(image, drive)
    if problems:
        for p in problems:
            err(p)
        return EXIT_ERROR
    print(c("\n3. Review", BOLD))
    if not confirm_device(drive, write_action(image), False):
        print("Cancelled. Nothing was written.")
        return EXIT_CANCELLED
    print(c("\n4. Write and verify", BOLD))
    return do_flash(image, drive, args)


def build_parser():
    p = argparse.ArgumentParser(
        prog="kitty-usb",
        description="KittyUSB writes KittyLinux (or any bootable ISO) to a USB drive and checks it, "
                    "or formats a drive. "
                    "With no options it opens the window.",
        epilog="Examples:\n"
               "  kitty-usb --list-drives\n"
               "  kitty-usb --download latest\n"
               "  kitty-usb --download latest --edition deck\n"
               "  kitty-usb --verify ~/Downloads/kittylinux-b001-x86_64.iso\n"
               "  kitty-usb --flash ~/Downloads/kittylinux-b001-x86_64.iso --device /dev/sdb\n"
               "  kitty-usb --format --device /dev/sdb --fs exfat --label MYSTICK\n\n"
               "Exit status: 0 ok, 1 error, 2 usage, 3 checksum mismatch, 130 cancelled.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    act = p.add_mutually_exclusive_group()
    act.add_argument("--gui", action="store_true", help="open the window (the default)")
    act.add_argument("--cli", action="store_true", help="step-by-step text mode")
    act.add_argument("--list-drives", action="store_true", help="show USB drives you can write to")
    act.add_argument("--list-isos", action="store_true",
                     help="show KittyLinux editions, releases and ISO files on this computer")
    act.add_argument("--verify", metavar="ISO", help="check an image's SHA-256")
    act.add_argument("--download", metavar="latest|TAG",
                     help="download a KittyLinux ISO and check it (TAG: like iso-b001 or iso-2026.12.17)")
    act.add_argument("--flash", metavar="ISO", help="write an image to the drive given with --device")

    act.add_argument("--format", action="store_true", help="make the drive given with --device a normal empty drive")

    o = p.add_argument_group("options")
    o.add_argument("--device", metavar="/dev/sdX", help="the whole drive to erase (with --flash or --format)")
    o.add_argument("--edition", metavar="ID",
                   help="--download: which edition, like deck or nvidia (default: the first in --list-isos)")
    o.add_argument("--fs", choices=list(FILESYSTEMS),
                   help="--format: the file system (default: fat32 up to 32 GB, exfat for bigger drives)")
    o.add_argument("--label", metavar="NAME", help="--format: a name for the drive")
    o.add_argument("--full", action="store_true", help="--format: overwrite the whole drive first (slow)")
    o.add_argument("--json", action="store_true",
                   help="machine-readable output for --list-drives, --list-isos, --verify")
    o.add_argument("--all", action="store_true", help="--list-drives: also show hidden disks and why")
    o.add_argument("--checksum", metavar="FILE|HEX", help="SHA-256 file or value to check against")
    o.add_argument("--offline", action="store_true", help="don't ask GitHub for the release checksum")
    o.add_argument("--output", metavar="DIR", help="--download: where to save (default: your Downloads folder)")
    o.add_argument("--yes", action="store_true",
                   help="--flash, --format: don't ask to confirm (the drive must still be named)")
    o.add_argument("--no-verify", action="store_true", help="--flash: don't read the drive back after writing")
    o.add_argument("--no-power-off", action="store_true", help="--flash: leave the drive powered on")
    o.add_argument("--skip-checksum", action="store_true", help="--flash: write even if the image can't be checked")
    o.add_argument("--allow-fixed", action="store_true",
                   help="also allow non-removable disks (never the system disk)")
    return p


def wants_gui(args):
    if args.gui:
        return True
    return not any((args.cli, args.list_drives, args.list_isos, args.verify, args.download, args.flash,
                    args.format))


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.device and not (args.flash or args.format):
        parser.error("--device only goes with --flash or --format")
    if (args.fs or args.label or args.full) and not args.format:
        parser.error("--fs, --label and --full only go with --format")
    if args.edition and not args.download:
        parser.error("--edition only goes with --download")
    print_banner(args)
    if wants_gui(args):
        if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")) and not args.gui:
            parser.print_help()
            return EXIT_USAGE
        from kitty_usb.gui import run

        return run()
    commands = [
        (args.cli, cmd_interactive), (args.list_drives, cmd_list_drives), (args.list_isos, cmd_list_isos),
        (args.verify, cmd_verify), (args.download, cmd_download), (args.flash, cmd_flash),
        (args.format, cmd_format),
    ]
    command = next(fn for flag, fn in commands if flag)
    try:
        return command(args)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return EXIT_CANCELLED
    except (ChecksumError, ReleaseError, FlashError, ImageError, DriveNotFound, UDisksError) as e:
        if isinstance(e, UDisksError) and e.dismissed:
            err("Cancelled at the password prompt. Nothing was written.")
            return EXIT_CANCELLED
        err(str(e))
        return EXIT_CHECKSUM if isinstance(e, ChecksumError) and "damaged" in str(e) else EXIT_ERROR
    except OSError as e:
        err(f"{e.filename or ''} {e.strerror or e}".strip())
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())

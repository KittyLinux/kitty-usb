<!-- SPDX-License-Identifier: GPL-3.0-or-later -->
# KittyUSB

**The easiest way to make a KittyLinux install USB, on any Linux.**

KittyUSB downloads the newest [KittyLinux](https://github.com/KittyLinux/kittylinux) ISO (or takes any bootable
ISO you already have), checks its SHA-256, writes it to a USB drive, reads it back to verify it, and powers the
drive off so it's safe to unplug. It can also format a drive. It works on KittyLinux, Arch, Ubuntu, Debian, Fedora and any other
distribution with udisks2.

It's built to be hard to get wrong:

- **Only USB and removable drives are offered.** The disk your system runs from (the one holding `/`, `/boot`,
  `/usr`, `/var`, `/home` or active swap) is always refused, even with `--allow-fixed`. So is the drive the ISO
  file itself is stored on.
- **Nothing is picked for you.** You choose the drive, then confirm it by its model, size and device path. In the
  terminal you type the device path (`/dev/sdb`) to confirm.
- **The drive is checked again right before writing or formatting**, so a stick swapped for another one with the same `/dev/sdX`
  name is caught.
- **No root.** KittyUSB runs as you. udisks2 opens the drive for writing after polkit asks for your password
  (`OpenForRestore`), so only that one write is privileged. It also does the formatting.
- **Checksums, twice.** The ISO is checked against its `.sha256` file. A KittyLinux ISO is also checked against the
  checksum published with its GitHub release, so a swapped ISO with a swapped `.sha256` next to it is still caught.
  After writing, the drive is read back and compared with what was written.

## The window

Run `kitty-usb`. Everything is on one page:

1. **Device:** choose the USB drive. Drives show up by themselves when you plug them in.
2. **Boot selection:** what goes on it.
   - *Newest KittyLinux* finds the newest version, downloads it and checks it. When it comes in several editions,
     like Deck or Server, you choose one below it.
   - *Choose an ISO file…* takes any bootable `.iso` or `.img`. **Check** compares it with its checksum. For an ISO in
     parts, choose the first one (`.iso.001`) with the others next to it.
   - *No image: format only* makes a normal empty drive.
3. **Format options** (only for *format only*): a name for the drive, the file system and quick format.
4. **START** asks once more, with the drive's name and size, before anything is erased.

| File system | Good for |
| --- | --- |
| FAT32 | Works everywhere. Files up to 4 GB. |
| exFAT | Windows, macOS and Linux, with big files. |
| ext4 | Linux only. |

Only file systems whose tools are installed are offered (`dosfstools`, `exfatprogs`, `e2fsprogs`). Without *Quick
format*, the whole drive is overwritten first, which can take hours on a big one.

## The command line

```text
kitty-usb                                  open the window
kitty-usb --cli                            step-by-step text mode
kitty-usb --list-drives [--all] [--json]   USB drives you can write to (--all: every disk, and why it's hidden)
kitty-usb --list-isos [--json]             KittyLinux editions and releases, and ISO files on this computer
kitty-usb --verify IMAGE.iso [--json]      check an image's SHA-256
kitty-usb --download latest [--edition ID] [--output DIR]
                                           download the newest KittyLinux ISO and check it
kitty-usb --flash IMAGE.iso --device /dev/sdX
kitty-usb --format --device /dev/sdX [--fs fat32|exfat|ext4] [--label NAME] [--full]
kitty-usb --help | --version
```

`--download` also takes a release tag, like `--download iso-b001`. The letter is `a` (alpha), `b` (beta) or `r` (release).
The first releases have a date instead, like `iso-2026.12.17`. Downloads go to your Downloads folder. A download that
stops goes on where it was when you start it again.

The newest version and its editions come from KittyLinux's website
([`downloads.json`](https://kittylinux.github.io/kittylinux/downloads.json)), or from GitHub releases when that list
isn't there. The ISO comes from the Internet Archive; if that doesn't work or is very slow, KittyUSB goes on with the
copy on GitHub, which may be in parts. ISOs are only downloaded over https from those two, and their size and checksum
must match before they're used.

Options for `--flash`:

| Option | Meaning |
| --- | --- |
| `--device /dev/sdX` | The whole drive to write to. Required: KittyUSB never chooses one. Partitions like `/dev/sdb1` are refused. |
| `--checksum FILE\|HEX` | A checksum file or SHA-256 value to check the image against. |
| `--offline` | Don't ask GitHub for the release checksum. |
| `--skip-checksum` | Write even if there's nothing to check the image against. |
| `--yes` | Don't ask to confirm the drive (for scripts). The drive must still be named. |
| `--no-verify` | Don't read the drive back after writing. |
| `--no-power-off` | Leave the drive powered on afterwards. |
| `--allow-fixed` | Also allow non-removable, non-USB disks. Never the system disk. |

Options for `--format` (`--device`, `--yes` and `--allow-fixed` work the same way):

| Option | Meaning |
| --- | --- |
| `--fs fat32\|exfat\|ext4` | The file system. Default: FAT32 for drives up to 32 GB, exFAT for bigger ones. |
| `--label NAME` | A name for the drive. Up to 11 characters for FAT32, 15 for exFAT, 16 for ext4. |
| `--full` | Overwrite the whole drive with zeros first. |

Exit status: `0` ok, `1` error, `2` usage, `3` checksum mismatch, `130` cancelled.

Example:

```console
$ kitty-usb --list-drives
● /dev/sdb         16.0 GB  SanDisk Cruzer Blade  [usb]
$ kitty-usb --download latest
$ kitty-usb --flash ~/Downloads/kittylinux-b001-x86_64.iso --device /dev/sdb
$ kitty-usb --format --device /dev/sdb --fs exfat --label MYSTICK
```

## Install

KittyUSB needs Python 3.10 or newer, PyGObject and udisks2. The window also needs GTK 4.12+ and libadwaita 1.5+
(Ubuntu 24.04, Debian 13, Fedora 40 and newer). The command line works without GTK.

**KittyLinux and Arch:** build the package in [`packaging/PKGBUILD`](packaging/PKGBUILD):

```sh
cd packaging && makepkg -si
```

**Ubuntu and Debian:**

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 udisks2 pipx
pipx install --system-site-packages git+https://github.com/KittyLinux/kitty-usb
```

**Fedora:**

```sh
sudo dnf install python3-gobject gtk4 libadwaita udisks2 pipx
pipx install --system-site-packages git+https://github.com/KittyLinux/kitty-usb
```

`--system-site-packages` lets KittyUSB use the PyGObject from your distribution.

**From a checkout, without installing:**

```sh
PYTHONPATH=src python3 -m kitty_usb
```

## Development

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e . pytest ruff
.venv/bin/ruff check .
.venv/bin/pytest
```

The tests use a fake udisks2 (`tests/fakes.py`) whose "drives" are temporary files. They never open a real disk.
The window tests open real windows, so they only run with `KITTY_USB_GUI_TESTS=1`.

Code layout (`src/kitty_usb/`):

| File | What it does |
| --- | --- |
| `udisks.py` | The only code that talks to D-Bus: listing objects, OpenForRestore/OpenForBackup, formatting, unmount, power off. |
| `drives.py` | Turns udisks2 objects into drives and decides which ones are safe. Finds the system disks from `/proc` and `/sys`. |
| `image.py` | Reads an ISO in parts (`.iso.001`, `.iso.002`, …) as one file. |
| `checksum.py` | SHA-256 files and checks. |
| `releases.py` | The newest KittyLinux and its editions, GitHub releases (tags like `iso-b001`), and downloading. |
| `flash.py` | Last checks, then write, read back and power off. |
| `format.py` | Partition table, file system and label for *format only*. |
| `cli.py`, `gui.py` | The command line and the GTK 4 + libadwaita window. Both use the same backend. |

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).

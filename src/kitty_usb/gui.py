# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""KittyUSB window (GTK 4 + libadwaita): drive, boot selection, format options, status, START."""

import os
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from kitty_usb import APP_ID, REPO, __version__  # noqa: E402
from kitty_usb.checksum import Cancelled, verify_image  # noqa: E402
from kitty_usb.drives import REASON_IMAGE, list_drives  # noqa: E402
from kitty_usb.flash import FlashError, flash, preflight  # noqa: E402
from kitty_usb.format import (  # noqa: E402
    available_filesystems,
    clean_label,
    default_filesystem,
    describe_format,
    format_drive,
    format_problems,
)
from kitty_usb.image import ImageError, image_key, image_name  # noqa: E402
from kitty_usb.releases import download, newest_editions, pick_edition  # noqa: E402
from kitty_usb.udisks import UDisksError  # noqa: E402
from kitty_usb.util import download_dir, human_eta, human_rate, human_size  # noqa: E402

CSS = """
@define-color accent_bg_color #ff5faf;
@define-color accent_fg_color #1a1a1a;
progressbar > trough, progressbar > trough > progress { min-height: 18px; border-radius: 4px; }
progressbar > trough > progress { background-color: #ff5faf; }
.section { font-weight: bold; }
"""

NEWEST, FILE, BROWSE, FORMAT = "newest", "file", "browse", "format"
IMAGE_FILES = ("*.iso", "*.img", "*.iso.001", "*.img.001")


def in_thread(work, done, *args):
    """Runs work(*args) in a thread, then done(result, error) on the GTK main loop."""
    def runner():
        try:
            result, error = work(*args), None
        except BaseException as e:  # noqa: BLE001 - every error is shown to the user
            result, error = None, e
        GLib.idle_add(lambda: done(result, error) and False)
    threading.Thread(target=runner, daemon=True).start()


def throttled(callback, every=0.1):
    """Wraps a progress callback from a worker thread: at most every `every` seconds, on the main loop."""
    last = [0.0, None]

    def wrapper(phase, done, total):
        now = time.monotonic()
        if now - last[0] >= every or phase != last[1] or done == total:
            last[:] = now, phase
            GLib.idle_add(lambda: callback(phase, done, total) and False)
    return wrapper


def dropdown():
    """A drop-down of plain strings that shortens long ones instead of growing the window."""
    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", lambda _f, item: item.set_child(
        Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE, width_chars=1)))
    factory.connect("bind", lambda _f, item: item.get_child().set_label(item.get_item().get_string()))
    return Gtk.DropDown(model=Gtk.StringList(), factory=factory, hexpand=True)


def fill(drop, texts, selected):
    model = drop.get_model()
    model.splice(0, model.get_n_items(), texts)
    drop.set_selected(selected)


def field(text, widget):
    """A small caption above its control."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
    box.append(Gtk.Label(label=text, xalign=0, mnemonic_widget=widget))
    box.append(widget)
    return box


def section(text):
    box = Gtk.Box(spacing=8, margin_top=6)
    label = Gtk.Label(label=text, xalign=0)
    label.add_css_class("section")
    box.append(label)
    box.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))
    return box


def row(*widgets, spacing=8):
    box = Gtk.Box(spacing=spacing)
    for w in widgets:
        box.append(w)
    return box


class Window(Adw.ApplicationWindow):
    def __init__(self, app, client=None):
        super().__init__(application=app, title="KittyUSB", default_width=460, resizable=False)
        self.client, self.client_error = client, ""
        self.mode, self.image, self.editions, self.release, self.release_error = NEWEST, None, [], None, ""
        self.drives, self.drive, self.filesystems = [], None, []
        self.checked = {}  # (path, size, mtime) of its files → VerifyResult
        self.cancel, self.busy, self.updating, self.fs_chosen = None, False, False, False
        self.phase, self.phase_start, self.phase_first, self.source = None, 0.0, 0, ""

        self.build()
        self.connect("close-request", self.on_close_request)
        self.connect_udisks()
        self.show_boot_list()
        self.refresh_drives()
        self.load_release()
        Gio.NetworkMonitor.get_default().connect(
            "network-changed", lambda _m, online: online and self.release is None and self.load_release())

    # ---------------------------------------------------------------- layout

    def build(self):
        self.device_list = dropdown()
        self.device_list.connect("notify::selected", self.on_device)
        self.boot_list = dropdown()
        self.boot_list.connect("notify::selected", self.on_boot)
        self.check_button = Gtk.Button(label="Check", tooltip_text="Compare the ISO with its checksum")
        self.check_button.connect("clicked", self.on_check)
        self.edition_list = dropdown()
        self.edition_list.connect("notify::selected", self.on_edition)
        self.edition_field = field("Edition", self.edition_list)
        self.verify_box = Gtk.CheckButton(label="Check the drive after writing", active=True)
        self.power_box = Gtk.CheckButton(label="Power off the drive when done", active=True)

        self.label_entry = Gtk.Entry(placeholder_text="No name", activates_default=True)
        self.fs_list = dropdown()
        self.fs_list.connect("notify::selected", self.on_filesystem)
        self.quick_box = Gtk.CheckButton(label="Quick format", active=True,
                                         tooltip_text="Turn off to overwrite the whole drive first. This is slow.")

        self.bar = Gtk.ProgressBar()
        self.status = Gtk.Label(xalign=0, hexpand=True, wrap=True, lines=2, ellipsize=Pango.EllipsizeMode.END,
                                width_chars=1, height_request=40, yalign=0)

        about = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About KittyUSB")
        about.connect("clicked", self.on_about)
        self.start = Gtk.Button(label="START", width_request=110)
        self.start.add_css_class("suggested-action")
        self.start.connect("clicked", self.on_start)
        self.close_button = Gtk.Button(label="CLOSE", width_request=110)
        self.close_button.connect("clicked", self.on_close_button)

        self.boot_options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.boot_options.append(self.verify_box)
        self.boot_options.append(self.power_box)
        self.format_options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.format_options.append(row(field("Volume label", self.label_entry), field("File system", self.fs_list),
                                       spacing=12))
        self.format_options.append(self.quick_box)
        self.controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for w in (section("Drive"), field("Device", self.device_list),
                  field("Boot selection", row(self.boot_list, self.check_button)),
                  self.edition_field, self.boot_options,
                  section("Format options"), self.format_options):
            self.controls.append(w)

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=4, margin_bottom=14,
                       margin_start=16, margin_end=16)
        for w in (self.controls, section("Status"), self.bar, self.status,
                  row(about, Gtk.Box(hexpand=True), self.start, self.close_button)):
            page.append(w)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)
        self.set_default_widget(self.start)

    def update(self):
        """Turns controls on and off to match what's selected."""
        self.controls.set_sensitive(not self.busy)
        self.edition_field.set_visible(self.mode == NEWEST and len(self.editions) > 1)
        self.boot_options.set_sensitive(self.mode != FORMAT)
        self.format_options.set_sensitive(self.mode == FORMAT and bool(self.filesystems))
        self.check_button.set_sensitive(self.image_path() is not None)
        ready = {NEWEST: self.release is not None, FILE: self.image is not None, FORMAT: bool(self.filesystems)}
        self.start.set_sensitive(not self.busy and self.drive is not None and ready[self.mode])
        self.close_button.set_label("CANCEL" if self.busy else "CLOSE")
        self.close_button.set_sensitive(True)

    def say(self, text, fraction=None):
        self.status.set_label(text)
        self.status.set_tooltip_text(text)
        if fraction is not None:
            self.bar.set_fraction(fraction)

    def say_ready(self):
        """The status line while nothing runs: what is still missing, or READY."""
        if self.client is None:
            text = f"Can't look for drives: {self.client_error}"
        elif self.mode == NEWEST and self.release is None:
            text = self.release_error or "Looking for the newest KittyLinux…"
        elif self.mode == FORMAT and not self.filesystems:
            text = "No formatting tools found. Install dosfstools or exfatprogs."
        elif not self.drives:
            text = self.no_drives
        elif self.drive is None:
            text = "Choose a device."
        else:
            text = "Ready."
            if self.mode == NEWEST:
                text += " It's already downloaded." if self.local_newest() else " It will be downloaded first."
        self.say(text, 0)

    # ---------------------------------------------------------------- drives

    def connect_udisks(self):
        try:
            if self.client is None:
                from kitty_usb.udisks import UDisksClient
                self.client = UDisksClient()
                self.client.subscribe_changes(self.on_drives_changed)
            self.filesystems = available_filesystems(self.client)
        except Exception as e:  # noqa: BLE001
            self.client, self.client_error = None, str(e)
        self.refresh_soon = 0

    def on_drives_changed(self):
        """udisks2 sends several signals per drive: wait for the last one."""
        if self.refresh_soon:
            GLib.source_remove(self.refresh_soon)

        def refresh():
            self.refresh_soon = 0
            self.refresh_drives()
            return False
        self.refresh_soon = GLib.timeout_add(700, refresh)

    def refresh_drives(self):
        if self.client is None or self.busy:
            return
        image = self.image_target()
        try:
            found = list_drives(self.client, include_refused=True, image=image)
        except Exception as e:  # noqa: BLE001
            self.say(f"Can't list the drives: {e}")
            return
        chosen = self.drive.identity() if self.drive else None
        before = [d.identity() for d in self.drives]
        self.drives = [d for d in found if d.eligible]
        holds_image = any(d.refusal == REASON_IMAGE and (d.bus == "usb" or d.removable) for d in found)
        self.no_drives = ("The ISO is on that drive. Copy it to your computer first." if holds_image
                          else "No USB drive found. Plug one in.")
        # Never pick a drive for the user: keep their choice, or go back to "Choose a drive"
        names = [d.describe() for d in self.drives]
        index = next((i for i, d in enumerate(self.drives, 1) if d.identity() == chosen), 0)
        self.updating = True
        fill(self.device_list, ["Choose a drive" if names else "No USB drive", *names], index)
        self.updating = False
        self.device_list.set_sensitive(bool(names))
        if index == 0 or before != [d.identity() for d in self.drives]:
            self.on_device()
        else:
            self.drive = self.drives[index - 1]

    def on_device(self, *_args):
        if self.updating:
            return
        index = self.device_list.get_selected()
        self.drive = self.drives[index - 1] if 0 < index <= len(self.drives) else None
        if self.drive and not self.fs_chosen:
            self.show_filesystems(default_filesystem(self.filesystems, self.drive.size))
        elif not self.fs_list.get_model().get_n_items():
            self.show_filesystems(self.filesystems[0] if self.filesystems else None)
        self.update()
        self.say_ready()

    def show_filesystems(self, selected):
        self.updating = True
        fill(self.fs_list, [fs.name for fs in self.filesystems],
             self.filesystems.index(selected) if selected else 0)
        self.updating = False

    def on_filesystem(self, *_args):
        if not self.updating:
            self.fs_chosen = True

    # ---------------------------------------------------------------- boot selection

    def show_boot_list(self):
        if self.release:
            newest = f"Newest KittyLinux: {self.release.version} ({human_size(self.release.iso_size)})"
        else:
            newest = "Newest KittyLinux"
        entries = [(NEWEST, newest)]
        if self.image:
            entries.append((FILE, image_name(self.image)))
        entries += [(BROWSE, "Choose an ISO file…"), (FORMAT, "No image: format only")]
        self.boot_modes = [mode for mode, _text in entries]
        self.updating = True
        fill(self.boot_list, [text for _mode, text in entries], self.boot_modes.index(self.mode))
        self.updating = False

    def on_boot(self, *_args):
        index = self.boot_list.get_selected()
        if self.updating or index >= len(self.boot_modes):
            return
        if self.boot_modes[index] == BROWSE:
            self.updating = True
            self.boot_list.set_selected(self.boot_modes.index(self.mode))
            self.updating = False
            self.browse()
            return
        self.select_mode(self.boot_modes[index])

    def select_mode(self, mode):
        self.mode = mode
        if mode == NEWEST and self.release is None:
            self.load_release()
        self.refresh_drives()  # the drive holding the ISO can't be written to
        self.update()
        self.say_ready()

    def browse(self):
        dialog = Gtk.FileDialog(title="Choose an ISO file")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        images = (*IMAGE_FILES, *map(str.upper, IMAGE_FILES))
        for name, patterns in (("Disk images (.iso, .img)", images), ("All files", "*")):
            f = Gtk.FileFilter(name=name)
            for pattern in patterns:
                f.add_pattern(pattern)
            filters.append(f)
        dialog.set_filters(filters)
        if os.path.isdir(download_dir()):
            dialog.set_initial_folder(Gio.File.new_for_path(download_dir()))

        def chosen(dlg, result):
            try:
                path = dlg.open_finish(result).get_path()
            except GLib.Error:
                return  # dismissed
            if path:
                self.set_image(path)
        dialog.open(self, None, chosen)

    def set_image(self, path):
        self.image, self.mode = path, FILE
        self.show_boot_list()
        self.select_mode(FILE)

    def load_release(self):
        self.release_error = ""

        def done(editions, error):
            self.editions, self.release_error = editions or [], str(error or "")
            self.release = pick_edition(self.editions) if self.editions else None
            self.updating = True
            fill(self.edition_list, [f"{e.edition_name}: {e.about}" if e.about else e.edition_name
                                     for e in self.editions],
                 self.editions.index(self.release) if self.release else 0)
            self.updating = False
            self.show_boot_list()
            if not self.busy:
                self.update()
                if self.mode == NEWEST:
                    self.say_ready()
        in_thread(newest_editions, done)

    def on_edition(self, *_args):
        index = self.edition_list.get_selected()
        if self.updating or index >= len(self.editions):
            return
        self.release = self.editions[index]
        self.show_boot_list()
        self.update()
        self.say_ready()

    def local_newest(self):
        """The newest ISO in the download folder, if it's there in full."""
        if self.release:
            path = os.path.join(download_dir(), self.release.iso_name)
            if os.path.isfile(path) and os.path.getsize(path) == self.release.iso_size:
                return path
        return None

    def image_path(self):
        """The ISO file on this computer that is selected now, or None."""
        return {NEWEST: self.local_newest(), FILE: self.image, FORMAT: None}[self.mode]

    def image_target(self):
        """Where the selected ISO is, or where it will be downloaded to."""
        if self.mode == NEWEST:
            return os.path.join(download_dir(), self.release.iso_name) if self.release else None
        return self.image_path()

    # ---------------------------------------------------------------- jobs

    def run_job(self, work, done, *args):
        """Runs work(*args, progress, cancel) with the window locked; done(result) only when it worked."""
        self.cancel = threading.Event()
        self.busy, self.phase = True, None
        self.update()

        def finished(result, error):
            self.busy = False
            self.update()
            if error is None:
                done(result)
            else:
                self.show_error(error)
        in_thread(work, finished, *args, throttled(self.on_progress), self.cancel)

    def on_progress(self, phase, done, total):
        now = time.monotonic()
        if phase != self.phase:
            self.phase, self.phase_start, self.phase_first = phase, now, done
            # Stopping halfway through these would leave the drive in a worse state
            self.close_button.set_sensitive(phase not in ("sync", "format", "finish"))
        names = {"check": "Checking the ISO", "download": f"Downloading from {self.source}", "write": "Writing",
                 "verify": "Checking the drive", "erase": "Erasing"}
        if phase not in names:
            self.say({"prepare": "Waiting for permission…", "sync": "Finishing the write…",
                      "format": "Formatting…", "finish": "Powering off the drive…"}.get(phase, phase),
                     0 if phase == "prepare" else 1)
            return
        fraction = done / total if total else 0
        rate = max(done - self.phase_first, 0) / max(now - self.phase_start, 1e-6)  # may continue a download
        left = f", {human_eta((total - done) / rate)} left" if rate and now - self.phase_start > 1 else ""
        self.say(f"{names[phase]}: {fraction:.0%}\n{human_size(done)} of {human_size(total)}, "
                 f"{human_rate(rate)}{left}", fraction)

    def show_error(self, error):
        self.refresh_drives()
        if isinstance(error, UDisksError) and error.dismissed:
            self.say("Cancelled at the password prompt. Nothing was changed.", 0)
        elif isinstance(error, Cancelled):
            changed = self.phase in ("write", "sync", "verify", "erase", "format")
            self.say("Cancelled. The drive isn't usable now: write or format it again." if changed
                     else "Cancelled. The drive wasn't changed."
                     + (" START goes on with the download." if self.phase == "download" else ""), 0)
        else:
            self.say(f"Failed: {error}", 0)
            self.message("That didn't work", str(error))

    def message(self, heading, body):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.present(self)

    def check_image(self, path, then):
        """Compares the ISO with its checksums (once per file), then calls then(result)."""
        key = image_key(path)
        if key in self.checked:
            then(self.checked[key])
            return

        def work(progress, cancel):
            return verify_image(path, progress=lambda d, t: progress("check", d, t), cancel=cancel)

        def done(result):
            self.checked[key] = result
            then(result)
        self.run_job(work, done)

    def on_check(self, _button):
        def then(result):
            self.say({"ok": "The ISO is good: its checksum matches.",
                      "unknown": "There's no checksum for this ISO, so it can't be checked.",
                      "mismatch": "The ISO is damaged or not the official one."}[result.status], 1)
            if result.status == "mismatch":
                self.say_mismatch()
        try:
            self.check_image(self.image_path(), then)
        except (ImageError, OSError) as e:
            self.show_error(e)

    def say_mismatch(self):
        self.say("The ISO is damaged or not the official one.", 0)
        self.message("Don't use this ISO", "Its checksum doesn't match, so it's damaged or not the official file. "
                                           "Download it again.")

    # ---------------------------------------------------------------- START

    def on_start(self, _button):
        if self.busy or self.drive is None:
            return
        try:
            {NEWEST: self.start_newest, FILE: self.start_file, FORMAT: self.start_format}[self.mode]()
        except (FlashError, ImageError, OSError) as e:
            self.show_error(e)

    def start_newest(self):
        drive, release = self.drive, self.release
        title = f"KittyLinux {release.version}" + (f" {release.edition_name}" if len(self.editions) > 1 else "")
        if release.iso_size > drive.size:
            raise FlashError(f"{title} needs a drive of {human_size(release.iso_size)} or more.")

        def work(progress, cancel):
            phase = "check" if self.local_newest() else "download"
            return download(release, download_dir(), lambda d, t: progress(phase, d, t), cancel,
                            on_source=lambda name, _problem: GLib.idle_add(on_source, name))

        def on_source(name):
            self.source = name
            self.say(f"Connecting to {name}…")
            return False

        def downloaded(path):
            self.show_boot_list()
            self.write(drive, path)
        self.confirm(drive, f"{title} will be written to it.",
                     lambda: self.run_job(work, downloaded))

    def start_file(self):
        drive, path = self.drive, self.image
        problems = preflight(path, drive)
        if problems:
            raise FlashError(" ".join(problems))

        def then(result):
            if result.status == "mismatch":
                self.say_mismatch()
                return
            self.say("Ready.", 0)
            note = "" if result.ok else "\n\nThere's no checksum for this file, so it can't be checked. " \
                                        "Only go on if you trust where it came from."
            self.confirm(drive, f"{image_name(path)} will be written to it.{note}",
                         lambda: self.write(drive, path))
        self.check_image(path, then)

    def start_format(self):
        drive, fs, quick = self.drive, self.filesystems[self.fs_list.get_selected()], self.quick_box.get_active()
        label = clean_label(fs, self.label_entry.get_text())
        problems = format_problems(drive, fs)
        if problems:
            raise FlashError(" ".join(problems))

        def work(progress, cancel):
            return format_drive(self.client, drive, fs, label, quick, progress, cancel)

        def done(result):
            self.refresh_drives()
            self.say(f"Done. The drive is empty and ready to use ({result.filesystem}).", 1)
        self.confirm(drive, f"It will be formatted as {describe_format(fs, label, quick)}.",
                     lambda: self.run_job(work, done))

    def confirm(self, drive, action, go):
        """The one place the user agrees to erase a drive: shows its name, size and device."""
        dialog = Adw.AlertDialog(
            heading=f"Erase {drive.name}?",
            body=f"{human_size(drive.size)}, {drive.device}\n\nEverything on this drive will be deleted. {action}")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("erase", "Erase")
        dialog.set_response_appearance("erase", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: r == "erase" and go())
        self.dialog = dialog
        dialog.present(self)

    def write(self, drive, path):
        verify, power_off = self.verify_box.get_active(), self.power_box.get_active()

        def work(progress, cancel):
            return flash(self.client, drive, path, progress, cancel, verify, power_off)

        def done(result):
            self.refresh_drives()
            text = "Done, and the drive matches the ISO." if result.verified else "Done."
            self.say(text + (" You can unplug it now." if result.powered_off
                             else "\n" + (result.note or "Eject it before you unplug it.")), 1)
        self.run_job(work, done)

    # ---------------------------------------------------------------- the rest

    def on_close_button(self, _button):
        if not self.busy:
            self.close()
            return
        self.cancel.set()
        self.close_button.set_sensitive(False)
        self.say("Stopping…")

    def on_close_request(self, _win):
        if not self.busy:
            return False
        dialog = Adw.AlertDialog(heading="Stop and quit?",
                                 body="KittyUSB is still working. The drive won't be usable if you quit now.")
        dialog.add_response("stay", "Keep going")
        dialog.add_response("quit", "Stop and quit")
        dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("stay")

        def response(_d, r):
            if r == "quit":
                self.cancel.set()
                self.busy = False
                self.close()
        dialog.connect("response", response)
        dialog.present(self)
        return True

    def on_about(self, _button):
        Adw.AboutDialog(
            application_name="KittyUSB",
            application_icon="drive-removable-media",
            developer_name="KittyLinux contributors",
            version=__version__,
            website=REPO,
            issue_url=f"{REPO}/issues",
            license_type=Gtk.License.GPL_3_0,
            comments="Write KittyLinux or any ISO to a USB drive, or format it.",
        ).present(self)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = self.props.active_window or Window(self)
        win.present()


def run():
    return App().run([sys.argv[0]])

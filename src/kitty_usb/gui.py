# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""KittyUSB window (GTK 4 + libadwaita): image → drive → review → write and verify."""

import os
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from kitty_usb import APP_ID, REPO, __version__  # noqa: E402
from kitty_usb.checksum import Cancelled, verify_image  # noqa: E402
from kitty_usb.drives import list_drives  # noqa: E402
from kitty_usb.flash import flash, preflight  # noqa: E402
from kitty_usb.releases import RELEASES_PAGE, download, list_releases, local_isos  # noqa: E402
from kitty_usb.util import download_dir, human_eta, human_rate, human_size  # noqa: E402

CSS = """
@define-color accent_color #ff5faf;
@define-color accent_bg_color #ff5faf;
@define-color accent_fg_color #1a1a1a;
@define-color window_bg_color #1a1a1a;
@define-color view_bg_color #1a1a1a;
@define-color headerbar_bg_color #1a1a1a;
.kitty-title { font-size: 24pt; font-weight: 800; }
.kitty-subtitle { font-size: 12pt; opacity: 0.8; }
.kitty-hero { padding: 12px 12px 0 12px; }
.kitty-ok { color: #3ec6e0; }
.kitty-bad { color: #ff6b6b; }
.kitty-warn { color: #ffb86b; }
.kitty-steps { font-size: 10pt; opacity: 0.7; }
progressbar > trough > progress { background-color: #ff5faf; min-height: 10px; }
progressbar > trough { min-height: 10px; }
.kitty-done image.icon { color: #3ec6e0; }
.kitty-failed image.icon { color: #ff6b6b; }
"""

STEPS = ("Image", "Drive", "Review", "Write")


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
    last = [0.0]

    def wrapper(*args):
        now = time.monotonic()
        finished = len(args) >= 2 and args[-2] == args[-1]
        if now - last[0] >= every or finished:
            last[0] = now
            GLib.idle_add(lambda: callback(*args) and False)
    return wrapper


def page_shell(title, tag, content, footer=None, header_end=None):
    """An Adw.NavigationPage with a header bar, a step line, scrolling content and an optional bottom bar."""
    view = Adw.ToolbarView()
    header = Adw.HeaderBar()
    if header_end:
        for w in header_end:
            header.pack_end(w)
    view.add_top_bar(header)
    view.set_content(content)
    if footer:
        bar = Gtk.Box(spacing=12, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        steps = Gtk.Label(xalign=0, hexpand=True, use_markup=True, label=" › ".join(
            f"<b>{s}</b>" if s == title else s for s in STEPS))
        steps.add_css_class("kitty-steps")
        bar.append(steps)
        for w in footer:
            bar.append(w)
        view.add_bottom_bar(bar)
    return Adw.NavigationPage(title=title, tag=tag, child=view)


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="KittyUSB", default_width=640, default_height=720)
        self.image = None
        self.verify_result = None
        self.drive = None
        self.release = None
        self.cancel = None
        self.busy = False
        self.udisks = None
        self.udisks_error = None
        try:
            from kitty_usb.udisks import UDisksClient
            self.udisks = UDisksClient()
            self.udisks.subscribe_changes(lambda: GLib.timeout_add(700, self._refresh_drives_once))
        except Exception as e:  # noqa: BLE001
            self.udisks_error = str(e)
        self._refresh_pending = False

        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.nav.add(self.build_image_page())
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)
        self.connect("close-request", self.on_close_request)
        self.load_release()

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=5))

    def about_button(self):
        b = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About KittyUSB")
        b.connect("clicked", self.on_about)
        return b

    # ---------------------------------------------------------------- 1. image

    def build_image_page(self):
        page = Adw.PreferencesPage()

        hero = Adw.PreferencesGroup()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, halign=Gtk.Align.CENTER)
        box.add_css_class("kitty-hero")
        title = Gtk.Label(use_markup=True, label=(
            '<span foreground="#ff5faf">Kitty</span><span foreground="#3ec6e0">USB</span>'))
        title.add_css_class("kitty-title")
        box.append(title)
        sub = Gtk.Label(label="Make a bootable USB drive in four steps.", wrap=True,
                        justify=Gtk.Justification.CENTER)
        sub.add_css_class("kitty-subtitle")
        box.append(sub)
        hero.add(box)
        page.add(hero)

        kitty = Adw.PreferencesGroup(title="KittyLinux")
        self.release_row = Adw.ActionRow(title="Latest KittyLinux", subtitle="Looking for the newest release…")
        self.release_row.add_prefix(Gtk.Image.new_from_icon_name("folder-download-symbolic"))
        self.download_button = Gtk.Button(label="Download", valign=Gtk.Align.CENTER, sensitive=False)
        self.download_button.add_css_class("suggested-action")
        self.download_button.connect("clicked", self.on_download)
        self.release_row.add_suffix(self.download_button)
        kitty.add(self.release_row)
        page.add(kitty)

        files = Adw.PreferencesGroup(title="Or use an image you have")
        browse = Adw.ActionRow(title="Choose an ISO file…", subtitle="Any bootable .iso or .img", activatable=True)
        browse.add_prefix(Gtk.Image.new_from_icon_name("document-open-symbolic"))
        browse.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        browse.connect("activated", self.on_browse)
        files.add(browse)
        for path, size in local_isos([download_dir()])[:5]:
            row = Adw.ActionRow(title=GLib.markup_escape_text(os.path.basename(path)),
                                subtitle=f"{human_size(size)} · in {GLib.markup_escape_text(os.path.dirname(path))}",
                                activatable=True)
            row.add_prefix(Gtk.Image.new_from_icon_name("media-optical-symbolic"))
            row.connect("activated", lambda _r, p=path: self.set_image(p))
            files.add(row)
        page.add(files)

        check = Adw.PreferencesGroup(title="Selected image")
        self.image_row = Adw.ActionRow(title="Nothing selected yet", subtitle="Download KittyLinux or choose a file")
        self.image_icon = Gtk.Image.new_from_icon_name("dialog-question-symbolic")
        self.image_row.add_prefix(self.image_icon)
        check.add(self.image_row)
        self.image_progress = Gtk.ProgressBar(visible=False, margin_top=8)
        check.add(self.image_progress)
        self.unchecked_row = Adw.SwitchRow(
            title="Use it without a checksum",
            subtitle="There's no .sha256 file to compare with. Only do this if you trust where it came from.",
            visible=False)
        self.unchecked_row.connect("notify::active", lambda *_a: self.update_image_next())
        check.add(self.unchecked_row)
        page.add(check)

        self.image_cancel = Gtk.Button(label="Stop", visible=False)
        self.image_cancel.connect("clicked", lambda _b: self.cancel and self.cancel.set())
        self.image_next = Gtk.Button(label="Next", sensitive=False)
        self.image_next.add_css_class("suggested-action")
        self.image_next.connect("clicked", lambda _b: self.push_drive_page())
        return page_shell("Image", "image", page, [self.image_cancel, self.image_next], [self.about_button()])

    def load_release(self):
        def done(releases, error):
            if error or not releases:
                self.release_row.set_subtitle(
                    f"Couldn't reach GitHub: {error}" if error else f"No release found at {RELEASES_PAGE}")
                return
            self.release = releases[0]
            self.release_row.set_title(f"KittyLinux {self.release.version}")
            self.release_row.set_subtitle(f"{self.release.iso_name} · {human_size(self.release.iso_size)}")
            self.download_button.set_sensitive(not self.busy)
        in_thread(list_releases, done)

    def set_busy(self, busy):
        self.busy = busy
        self.download_button.set_sensitive(not busy and self.release is not None)
        self.image_cancel.set_visible(busy)
        self.image_progress.set_visible(busy)
        self.update_image_next()

    def on_download(self, _button):
        release = self.release
        self.cancel = threading.Event()
        self.set_busy(True)
        self.image_row.set_title(f"Downloading {release.iso_name}")
        self.image_row.set_subtitle(f"to {download_dir()}")
        self.image_icon.set_from_icon_name("folder-download-symbolic")
        start = time.monotonic()

        def progress(done, total):
            frac = done / total if total else 0
            self.image_progress.set_fraction(frac)
            rate = done / max(time.monotonic() - start, 1e-6)
            left = (total - done) / rate if rate else None
            self.image_progress.set_text(
                f"{human_size(done)} of {human_size(total)} · {human_rate(rate)} · {human_eta(left)} left")
            self.image_progress.set_show_text(True)

        def done(path, error):
            self.set_busy(False)
            if error:
                self.image_row.set_title("Download stopped" if isinstance(error, Cancelled) else "Download failed")
                self.image_row.set_subtitle(GLib.markup_escape_text(str(error) or "Cancelled"))
                self.image_icon.set_from_icon_name("dialog-error-symbolic")
                return
            self.toast("Downloaded, and the checksum matches the release")
            self.set_image(path)
        in_thread(download, done, release, download_dir(), throttled(progress), self.cancel)

    def on_browse(self, _row):
        dialog = Gtk.FileDialog(title="Choose a disk image")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        iso = Gtk.FileFilter(name="Disk images (.iso, .img)")
        for pattern in ("*.iso", "*.ISO", "*.img", "*.IMG"):
            iso.add_pattern(pattern)
        anything = Gtk.FileFilter(name="All files")
        anything.add_pattern("*")
        filters.append(iso)
        filters.append(anything)
        dialog.set_filters(filters)
        dialog.set_default_filter(iso)
        if os.path.isdir(download_dir()):
            dialog.set_initial_folder(Gio.File.new_for_path(download_dir()))

        def chosen(dlg, result):
            try:
                f = dlg.open_finish(result)
            except GLib.Error:
                return  # dismissed
            if f and f.get_path():
                self.set_image(f.get_path())
        dialog.open(self, None, chosen)

    def set_image(self, path):
        if self.busy:
            return
        self.image, self.verify_result = path, None
        self.unchecked_row.set_visible(False)
        self.unchecked_row.set_active(False)
        self.cancel = threading.Event()
        self.set_busy(True)
        name = GLib.markup_escape_text(os.path.basename(path))
        self.image_row.set_title(name)
        self.image_row.set_subtitle("Checking the SHA-256 checksum…")
        self.image_icon.set_from_icon_name("content-loading-symbolic")
        self.image_progress.set_show_text(False)

        def progress(done, total):
            self.image_progress.set_fraction(done / total if total else 0)

        def done(result, error):
            self.set_busy(False)
            self.image_icon.remove_css_class("kitty-ok")
            self.image_icon.remove_css_class("kitty-bad")
            self.image_icon.remove_css_class("kitty-warn")
            size = human_size(os.path.getsize(path)) if os.path.exists(path) else ""
            if error:
                self.image = None
                self.image_row.set_subtitle(GLib.markup_escape_text(
                    "Check stopped" if isinstance(error, Cancelled) else f"Couldn't check it: {error}"))
                self.image_icon.set_from_icon_name("dialog-error-symbolic")
                self.image_icon.add_css_class("kitty-bad")
            elif result.status == "ok":
                sources = ", ".join("the release" if s.startswith("KittyLinux release") else os.path.basename(s)
                                    for s, _h in result.expected)
                self.image_row.set_subtitle(GLib.markup_escape_text(f"{size} · checksum matches {sources}"))
                self.image_icon.set_from_icon_name("emblem-ok-symbolic")
                self.image_icon.add_css_class("kitty-ok")
            elif result.status == "mismatch":
                self.image_row.set_subtitle(
                    "Checksum does NOT match: the file is damaged or not the official one. Download it again.")
                self.image_icon.set_from_icon_name("dialog-error-symbolic")
                self.image_icon.add_css_class("kitty-bad")
            else:
                self.image_row.set_subtitle(GLib.markup_escape_text(f"{size} · " + " ".join(result.notes)))
                self.image_icon.set_from_icon_name("dialog-warning-symbolic")
                self.image_icon.add_css_class("kitty-warn")
                self.unchecked_row.set_visible(True)
            self.verify_result = result
            self.update_image_next()
        in_thread(verify_image, done, path, None, True, None, throttled(progress), self.cancel)

    def update_image_next(self):
        r = self.verify_result
        accepted = r and (r.status == "ok" or (r.status == "unknown" and self.unchecked_row.get_active()))
        ok = bool(self.image and accepted)
        self.image_next.set_sensitive(ok and not self.busy)

    # ---------------------------------------------------------------- 2. drive

    def push_drive_page(self):
        self.drive = None
        self.drive_group = Adw.PreferencesGroup(
            title="USB drives", description="Only removable USB drives are shown. Your system disk never is.")
        self.hidden_row = Adw.ExpanderRow(title="Hidden disks", subtitle="Disks KittyUSB won't write to, and why")
        self.hidden_row.add_prefix(Gtk.Image.new_from_icon_name("action-unavailable-symbolic"))
        hidden_group = Adw.PreferencesGroup()
        hidden_group.add(self.hidden_row)
        self.drive_rows = []
        self.hidden_rows = []

        self.empty = Adw.StatusPage(icon_name="drive-removable-media-symbolic", title="Plug in a USB drive",
                                    description="It shows up here by itself. 4 GB or bigger works for KittyLinux.")
        prefs = Adw.PreferencesPage()
        prefs.add(self.drive_group)
        prefs.add(hidden_group)
        self.drive_stack = Gtk.Stack()
        self.drive_stack.add_named(self.empty, "empty")
        self.drive_stack.add_named(prefs, "list")

        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Look for drives again")
        refresh.connect("clicked", lambda _b: self.refresh_drives())
        self.drive_next = Gtk.Button(label="Next", sensitive=False)
        self.drive_next.add_css_class("suggested-action")
        self.drive_next.connect("clicked", lambda _b: self.push_review_page())
        self.nav.push(page_shell("Drive", "drive", self.drive_stack, [self.drive_next], [refresh]))
        self.refresh_drives()

    def _refresh_drives_once(self):
        if self.nav.get_visible_page() and self.nav.get_visible_page().get_tag() == "drive":
            self.refresh_drives()
        return False

    def refresh_drives(self):
        if self.udisks is None:
            self.empty.set_title("udisks2 isn't available")
            self.empty.set_description(GLib.markup_escape_text(self.udisks_error or ""))
            self.drive_stack.set_visible_child_name("empty")
            return
        try:
            drives = list_drives(self.udisks, include_refused=True, image=self.image)
        except Exception as e:  # noqa: BLE001
            self.toast(f"Couldn't list drives: {e}")
            return
        previous = self.drive.identity() if self.drive else None
        for row in self.drive_rows:
            self.drive_group.remove(row)
        for row in self.hidden_rows:
            self.hidden_row.remove(row)
        self.drive_rows, self.hidden_rows = [], []
        self.drive = None
        group = None
        usable = [d for d in drives if d.eligible]
        for d in usable:
            row = Adw.ActionRow(title=GLib.markup_escape_text(d.name),
                                subtitle=GLib.markup_escape_text(f"{human_size(d.size)} · {d.device}"),
                                activatable=True)
            row.add_prefix(Gtk.Image.new_from_icon_name("drive-removable-media-symbolic"))
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            if group:
                check.set_group(group)
            group = group or check
            check.connect("toggled", self.on_drive_toggled, d)
            row.add_suffix(check)
            row.set_activatable_widget(check)
            if previous and d.identity() == previous:
                check.set_active(True)
            self.drive_group.add(row)
            self.drive_rows.append(row)
        for d in drives:
            if d.eligible:
                continue
            row = Adw.ActionRow(title=GLib.markup_escape_text(f"{d.name} ({human_size(d.size)}, {d.device or '?'})"),
                                subtitle=GLib.markup_escape_text(d.refusal))
            self.hidden_row.add_row(row)
            self.hidden_rows.append(row)
        self.hidden_row.set_visible(bool(self.hidden_rows))
        self.drive_stack.set_visible_child_name("list" if usable else "empty")
        self.drive_next.set_sensitive(self.drive is not None)

    def on_drive_toggled(self, check, drive):
        if check.get_active():
            self.drive = drive
        elif self.drive is drive:
            self.drive = None
        self.drive_next.set_sensitive(self.drive is not None)

    # ---------------------------------------------------------------- 3. review

    def push_review_page(self):
        drive, image = self.drive, self.image
        problems = preflight(image, drive)
        if problems:
            self.toast(" ".join(problems))
            return
        page = Adw.PreferencesPage()
        warn = Adw.PreferencesGroup()
        label = Gtk.Label(wrap=True, xalign=0, use_markup=True, label=(
            f"<b>Everything on {GLib.markup_escape_text(drive.name)} will be erased.</b> "
            "Copy anything you want to keep off it first."))
        label.add_css_class("kitty-warn")
        warn.add(label)
        page.add(warn)

        g_image = Adw.PreferencesGroup(title="Image")
        g_image.add(self._info_row("File", os.path.basename(image), "media-optical-symbolic"))
        g_image.add(self._info_row("Size", human_size(os.path.getsize(image)), "drive-harddisk-symbolic"))
        status = self.verify_result.status if self.verify_result else "unknown"
        g_image.add(self._info_row("Checksum", "matches" if status == "ok" else "not checked",
                                   "emblem-ok-symbolic" if status == "ok" else "dialog-warning-symbolic"))
        page.add(g_image)

        g_drive = Adw.PreferencesGroup(title="Drive to erase")
        g_drive.add(self._info_row("Model", drive.name, "drive-removable-media-symbolic"))
        g_drive.add(self._info_row("Size", human_size(drive.size), "drive-harddisk-symbolic"))
        g_drive.add(self._info_row("Device", drive.device, "computer-symbolic"))
        if drive.mountpoints:
            g_drive.add(self._info_row("Mounted at", ", ".join(drive.mountpoints) + " (will be unmounted)",
                                       "folder-symbolic"))
        page.add(g_drive)

        g_opts = Adw.PreferencesGroup(title="After writing")
        self.verify_switch = Adw.SwitchRow(
            title="Read back and verify", subtitle="Recommended. Catches bad or fake drives.", active=True)
        self.poweroff_switch = Adw.SwitchRow(
            title="Power off the drive", subtitle="So it's safe to unplug", active=True)
        g_opts.add(self.verify_switch)
        g_opts.add(self.poweroff_switch)
        page.add(g_opts)

        write = Gtk.Button(label="Erase and write…")
        write.add_css_class("destructive-action")
        write.connect("clicked", self.on_write_clicked)
        self.nav.push(page_shell("Review", "review", page, [write]))

    def _info_row(self, title, value, icon):
        row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(value), subtitle_selectable=True)
        row.add_css_class("property")
        row.add_prefix(Gtk.Image.new_from_icon_name(icon))
        return row

    def on_write_clicked(self, _button):
        d = self.drive
        dialog = Adw.AlertDialog(
            heading=f"Erase {d.name}?",
            body=f"{human_size(d.size)}, {d.device}\n\nAll files on this drive will be lost. "
                 "Your password may be asked next.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("erase", f"Erase {d.device}")
        dialog.set_response_appearance("erase", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: r == "erase" and self.push_flash_page())
        dialog.present(self)

    # ---------------------------------------------------------------- 4. write and verify

    def push_flash_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, valign=Gtk.Align.CENTER,
                      margin_start=36, margin_end=36)
        self.flash_title = Gtk.Label(label="Waiting for permission…", wrap=True)
        self.flash_title.add_css_class("title-2")
        self.flash_bar = Gtk.ProgressBar()
        self.flash_detail = Gtk.Label(label="Your password may be asked to write to the drive.", wrap=True)
        self.flash_detail.add_css_class("dim-label")
        for w in (self.flash_title, self.flash_bar, self.flash_detail):
            box.append(w)
        self.flash_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.flash_stack.add_named(box, "progress")
        self.flash_result = Adw.StatusPage()
        self.flash_stack.add_named(self.flash_result, "result")

        self.flash_cancel = Gtk.Button(label="Cancel")
        self.flash_cancel.connect("clicked", self.on_flash_cancel)
        self.flash_again = Gtk.Button(label="Write another", visible=False)
        self.flash_again.connect("clicked", lambda _b: self.nav.pop_to_tag("image"))
        self.flash_close = Gtk.Button(label="Close", visible=False)
        self.flash_close.add_css_class("suggested-action")
        self.flash_close.connect("clicked", lambda _b: self.close())
        page = page_shell("Write", "flash", self.flash_stack, [self.flash_cancel, self.flash_again, self.flash_close])
        page.set_can_pop(False)
        self.flash_page = page
        self.nav.push(page)

        self.cancel = threading.Event()
        self.busy = True
        self.phase_start = {}
        in_thread(flash, self.on_flash_done, self.udisks, self.drive, self.image,
                  throttled(self.on_flash_progress, 0.2), self.cancel,
                  self.verify_switch.get_active(), self.poweroff_switch.get_active())

    def on_flash_progress(self, phase, done, total):
        now = time.monotonic()
        start = self.phase_start.setdefault(phase, now)
        titles = {"prepare": "Waiting for permission…", "write": "Writing…", "sync": "Finishing the write…",
                  "verify": "Verifying…", "finish": "Powering off the drive…"}
        self.flash_title.set_label(titles.get(phase, phase))
        if phase in ("write", "verify"):
            self.flash_bar.set_fraction(done / total if total else 0)
            rate = done / max(now - start, 1e-6)
            left = (total - done) / rate if rate else None
            step = "Step 1 of 2" if phase == "write" else "Step 2 of 2"
            self.flash_detail.set_label(f"{step} · {human_size(done)} of {human_size(total)} · "
                                        f"{human_rate(rate)} · {human_eta(left)} left")
        elif phase in ("sync", "finish"):
            self.flash_bar.pulse()
            self.flash_detail.set_label("Almost done. Don't unplug the drive.")

    def on_flash_cancel(self, _button):
        if self.cancel:
            self.cancel.set()
        self.flash_cancel.set_sensitive(False)
        self.flash_title.set_label("Stopping…")

    def on_flash_done(self, result, error):
        self.busy = False
        self.flash_page.set_can_pop(True)
        self.flash_cancel.set_visible(False)
        self.flash_close.set_visible(True)
        self.flash_again.set_visible(True)
        r = self.flash_result
        if error is None:
            r.set_icon_name("emblem-ok-symbolic")
            r.add_css_class("kitty-done")
            r.set_title("Your USB drive is ready")
            lines = [f"Wrote {human_size(result.bytes_written)} in {human_eta(result.seconds)}."]
            if result.verified:
                lines.append("Read back and verified: it matches the image.")
            lines.append("It's powered off: you can unplug it now." if result.powered_off
                         else (result.note or "Eject it from your file manager before unplugging it."))
            r.set_description(GLib.markup_escape_text("\n".join(lines)))
        else:
            from kitty_usb.udisks import UDisksError
            r.set_icon_name("dialog-error-symbolic")
            r.add_css_class("kitty-failed")
            if isinstance(error, UDisksError) and error.dismissed:
                r.set_title("Cancelled")
                r.set_description("The password prompt was closed. Nothing was written.")
            elif isinstance(error, Cancelled):
                r.set_title("Stopped")
                r.set_description("The drive is only partly written. Write it again before using it.")
            else:
                r.set_title("Something went wrong")
                r.set_description(GLib.markup_escape_text(str(error)))
            self.flash_again.set_label("Try again")
        self.flash_stack.set_visible_child_name("result")

    # ---------------------------------------------------------------- misc

    def on_close_request(self, _win):
        if not self.busy:
            return False
        dialog = Adw.AlertDialog(
            heading="Stop and quit?",
            body="KittyUSB is still working. Quitting now leaves the drive or download unfinished.")
        dialog.add_response("stay", "Keep going")
        dialog.add_response("quit", "Stop and quit")
        dialog.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("stay")

        def response(_d, r):
            if r == "quit":
                if self.cancel:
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
            comments="Make a bootable KittyLinux USB drive on any Linux. 🐱",
        ).present(self)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = self.props.active_window or Window(self)
        win.present()


def run():
    return App().run([sys.argv[0]])

# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 KittyLinux contributors
"""Thin wrapper around the udisks2 D-Bus API.

Everything that touches the system bus lives here, so the rest of KittyUSB can
be tested with a fake client. KittyUSB never runs as root: udisks2 opens the
device for us after polkit has asked the user (OpenForRestore / OpenForBackup).
"""

BUS_NAME = "org.freedesktop.UDisks2"
ROOT = "/org/freedesktop/UDisks2"
IFACE_BLOCK = "org.freedesktop.UDisks2.Block"
IFACE_DRIVE = "org.freedesktop.UDisks2.Drive"
IFACE_FS = "org.freedesktop.UDisks2.Filesystem"
IFACE_PARTITION = "org.freedesktop.UDisks2.Partition"
IFACE_PARTITION_TABLE = "org.freedesktop.UDisks2.PartitionTable"
IFACE_SWAP = "org.freedesktop.UDisks2.Swapspace"
IFACE_ENCRYPTED = "org.freedesktop.UDisks2.Encrypted"


class UDisksError(Exception):
    """A udisks2 call failed. `dismissed` is true when the user cancelled the password prompt."""

    def __init__(self, message, dbus_name=""):
        super().__init__(message)
        self.dbus_name = dbus_name

    @property
    def dismissed(self):
        return self.dbus_name.endswith("NotAuthorizedDismissed")

    @property
    def not_authorized(self):
        return "NotAuthorized" in self.dbus_name


class UDisksClient:
    """Talks to udisksd on the system bus."""

    def __init__(self, connection=None):
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._Gio = Gio
        self._GLib = GLib
        try:
            self.bus = connection or Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error as err:
            raise UDisksError(f"Can't reach the system bus: {err.message}") from err

    # ---- low level

    def _error(self, err):
        name = self._Gio.DBusError.get_remote_error(err) or ""
        message = self._Gio.DBusError.strip_remote_error(err) if name else None
        message = message or err.message
        if name == "org.freedesktop.DBus.Error.ServiceUnknown":
            message = "udisks2 is not running. Install udisks2 (it ships with most desktops) and try again."
        return UDisksError(message, name)

    def _options(self, interactive=True):
        return {"auth.no_user_interaction": self._GLib.Variant("b", not interactive)}

    def call(self, path, iface, method, args=None, reply="()", timeout_ms=-1):
        GLib = self._GLib
        try:
            result = self.bus.call_sync(
                BUS_NAME, path, iface, method, args, GLib.VariantType(reply),
                self._Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, timeout_ms, None)
        except GLib.Error as err:
            raise self._error(err) from err
        return result.unpack()

    def _open_fd(self, path, method, args):
        GLib = self._GLib
        try:
            result, fds = self.bus.call_with_unix_fd_list_sync(
                BUS_NAME, path, IFACE_BLOCK, method, args, GLib.VariantType("(h)"),
                self._Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION,
                10 * 60 * 1000,  # the user may take a while to type the password
                None, None)
        except GLib.Error as err:
            raise self._error(err) from err
        return fds.get(result.unpack()[0])

    # ---- the API KittyUSB uses (keep in step with tests/fakes.py)

    def managed_objects(self):
        """{object_path: {interface: {property: value}}} for every udisks2 object."""
        (objects,) = self.call(ROOT, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects",
                               reply="(a{oa{sa{sv}}})")
        return objects

    def open_for_restore(self, block_path):
        """A write-only fd for the whole device; polkit asks for the password if needed."""
        GLib = self._GLib
        try:
            return self._open_fd(block_path, "OpenForRestore",
                                 GLib.Variant("(a{sv})", (self._options(),)))
        except UDisksError as err:
            if "UnknownMethod" not in err.dbus_name:
                raise
        # udisks2 older than 2.7: fall back to OpenDevice
        return self._open_fd(block_path, "OpenDevice", GLib.Variant("(sa{sv})", ("w", self._options())))

    def open_for_backup(self, block_path):
        """A read-only fd for the whole device, used to read back and verify."""
        GLib = self._GLib
        try:
            return self._open_fd(block_path, "OpenForBackup",
                                 GLib.Variant("(a{sv})", (self._options(),)))
        except UDisksError as err:
            if "UnknownMethod" not in err.dbus_name:
                raise
        return self._open_fd(block_path, "OpenDevice", GLib.Variant("(sa{sv})", ("r", self._options())))

    def unmount(self, fs_path):
        self.call(fs_path, IFACE_FS, "Unmount", self._GLib.Variant("(a{sv})", (self._options(),)))

    def rescan(self, block_path):
        self.call(block_path, IFACE_BLOCK, "Rescan", self._GLib.Variant("(a{sv})", (self._options(),)))

    def power_off(self, drive_path):
        self.call(drive_path, IFACE_DRIVE, "PowerOff", self._GLib.Variant("(a{sv})", (self._options(),)))

    def eject(self, drive_path):
        self.call(drive_path, IFACE_DRIVE, "Eject", self._GLib.Variant("(a{sv})", (self._options(),)))

    def subscribe_changes(self, callback):
        """Calls callback() when a drive or block device appears or goes away (GUI use)."""
        ids = []
        for signal in ("InterfacesAdded", "InterfacesRemoved"):
            ids.append(self.bus.signal_subscribe(
                BUS_NAME, "org.freedesktop.DBus.ObjectManager", signal, ROOT, None,
                self._Gio.DBusSignalFlags.NONE, lambda *_a: callback()))
        return ids

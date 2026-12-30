"""
SeamlessMonitor  (Windows 10/11, Python 3.8+, no extra packages)

A system tray app for two PCs that share monitors, mouse and keyboard.
  * Left click the tray icon:  panel with the extended display, mouse and
    keyboard sharing, and the Dell P2422H input (HDMI, DisplayPort, VGA)
  * Right click:               menu with the same switches, setup and exit
Keys in the panel: Space = extended display, 1/2/3 = input, Esc = close.

Mouse and keyboard sharing: run SeamlessMonitor on both PCs and pair them once
(right click > Connect two PCs). Then move the pointer past the edge of the
screen, or press Ctrl + Alt + K, to use the other PC. Text, pictures and
files that you copy on one PC can be pasted on the other.

    python SeamlessMonitor.pyw           start and open the panel
    python SeamlessMonitor.pyw --tray    start quietly in the tray
    python SeamlessMonitor.pyw --demo    try the panel, changes nothing
"""
import base64
import collections
import ctypes as C
import hashlib
import hmac
import ipaddress
import json
import math
import os
import queue
import secrets
import shutil
import socket
import struct as binary
import sys
import tempfile
import threading
import time
import tkinter as tk
import zlib
from dataclasses import dataclass
from pathlib import Path
from tkinter import messagebox
from typing import Optional

TITLE = "SeamlessMonitor"
OLD_TITLES = ("ViewSwitch", "seamlessMonitor")       # earlier versions
MODEL = "P2422H"
PORT = 24880                    # network port for mouse and keyboard sharing
PART = 60000                     # bytes of a copy sent at a time
FILE_LIMIT = 2_000_000_000       # bytes, for one copy of files
# key: (text under the icon, input number). You can change the text, for
# example to "PC-1".
INPUTS = {
    "hdmi": ("HDMI", 0x11),
    "dp": ("DisplayPort", 0x0F),
    "vga": ("VGA", 0x01),
}

LIGHT = dict(back="#ffffff", border="#d5d9e0", line="#e8ebf0", text="#1b1f27", soft="#5c6470",
             tile="#f1f3f6", hover="#e4e8ee", active="#dfeaff", accent="#2563eb",
             off="#858d99", knob="#ffffff", disabled="#a3abb6", error="#b42318")
DARK = dict(back="#22252b", border="#3b404a", line="#343942", text="#f3f5f8", soft="#a7afbb",
            tile="#2e323a", hover="#3a3f49", active="#25406c", accent="#6aa6ff",
            off="#6f7783", knob="#ffffff", disabled="#6b7380", error="#ff9a8f")


# ------------------------------------------------------------------ pictures
# Shapes are functions that give the distance from a point to the shape's edge
# (negative inside). That draws smooth edges at every Windows display scale.
def box(x, y, w, h, r):
    cx, cy, hw, hh = x + w / 2, y + h / 2, w / 2 - r, h / 2 - r

    def distance(px, py):
        dx, dy = abs(px - cx) - hw, abs(py - cy) - hh
        return math.hypot(max(dx, 0), max(dy, 0)) + min(max(dx, dy), 0) - r
    return distance


def circle(x, y, r):
    return lambda px, py: math.hypot(px - x, py - y) - r


def polygon(points, r):
    """Polygon with rounded corners; the corners lie r inside the edge."""
    edges = list(zip(points, points[1:] + points[:1]))

    def distance(px, py):
        nearest, inside = 1e9, False
        for (ax, ay), (bx, by) in edges:
            ex, ey = bx - ax, by - ay
            t = max(0, min(1, ((px - ax) * ex + (py - ay) * ey) / (ex * ex + ey * ey)))
            nearest = min(nearest, math.hypot(px - ax - t * ex, py - ay - t * ey))
            if (ay > py) != (by > py) and px < ax + (py - ay) * ex / ey:
                inside = not inside
        return (-nearest if inside else nearest) - r
    return distance


def outline(shape, width):
    return lambda px, py: abs(shape(px, py)) - width / 2


def rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def paint(width, height, scale, layers):
    """Draw [(shape, color)] and return RGBA pixels. Color None erases."""
    pixels = bytearray()
    layers = [(shape, color and rgb(color)) for shape, color in layers]
    for j in range(height):
        for i in range(width):
            x, y = (i + 0.5) / scale, (j + 0.5) / scale
            r = g = b = alpha = 0.0
            for shape, color in layers:
                cover = 0.5 - shape(x, y) * scale
                if cover <= 0:
                    continue
                cover = min(cover, 1.0)
                keep = 1 - cover
                r, g, b, alpha = r * keep, g * keep, b * keep, alpha * keep
                if color:
                    r, g, b = (r + color[0] * cover, g + color[1] * cover, b + color[2] * cover)
                    alpha += cover
            if alpha:
                pixels += bytes((round(r / alpha), round(g / alpha), round(b / alpha),
                                 round(alpha * 255)))
            else:
                pixels += b"\0\0\0\0"
    return bytes(pixels)


def png(pixels, width, height):
    def chunk(kind, data):
        return (binary.pack(">I", len(data)) + kind + data
                + binary.pack(">I", zlib.crc32(kind + data)))

    rows = b"".join(b"\0" + pixels[y * width * 4:(y + 1) * width * 4] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", binary.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def windows_icon(pixels, size):
    """RGBA pixels as the bitmap that CreateIconFromResourceEx expects."""
    rows = []
    for y in reversed(range(size)):
        row = bytearray(pixels[y * size * 4:(y + 1) * size * 4])
        row[0::4], row[2::4] = row[2::4], row[0::4]
        rows.append(bytes(row))
    mask = bytes((size + 31) // 32 * 4 * size)
    return (binary.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
            + b"".join(rows) + mask)


def logo_pixels(size):
    """Two overlapping screens."""
    return paint(size, size, size / 16, [
        (box(5.2, 1.2, 10.3, 8.6, 1.8), "#7db2ff"),
        (box(-0.6, 4.2, 12.6, 10.8, 2.8), None),
        (box(0.5, 5.3, 10.4, 8.6, 1.8), "#2f7bf6")])


def connector(kind, color):
    if kind == "vga":
        pins = [circle(14 + 4 * n, y, 1.25) for y in (7.8, 12, 16.2) for n in range(5)]
        shell = polygon([(11, 6), (33, 6), (30.6, 18), (13.4, 18)], 3)
        shapes = [outline(shell, 2), circle(3, 12, 1.8), circle(41, 12, 1.8)] + pins
    else:
        points = [(6.5, 6.5), (37.5, 6.5)]
        points += [(37.5, 12), (32.5, 17.5)] if kind == "hdmi" else [(37.5, 17.5)]
        points += [(11.5, 17.5), (6.5, 12)]
        shapes = [outline(polygon(points, 2.5), 2), box(11, 9.5, 22, 3, 0.6)]
    return [(shape, color) for shape in shapes]


@dataclass
class Monitor:
    gdi: str                    # Windows name, e.g. \\.\DISPLAY1
    name: str
    shared: bool                # True in Duplicate mode
    input: Optional[int]        # current input, None if it cannot be read


# ---------------------------------------------------------------- Windows API
u16, u32, i32, WCHAR = C.c_uint16, C.c_uint32, C.c_int32, C.c_wchar


def struct(name, *fields, pack=None):
    body = {"_fields_": list(fields)}
    if pack:
        body["_pack_"] = pack
        body["_layout_"] = "ms"
    return type(name, (C.Structure,), body)


LUID = struct("LUID", ("low", u32), ("high", i32))
PATH = struct(
    "PATH",
    ("srcAdapter", LUID), ("srcId", u32), ("srcMode", u32), ("srcStatus", u32),
    ("tgtAdapter", LUID), ("tgtId", u32), ("tgtMode", u32), ("tech", u32),
    ("rotation", u32), ("scaling", u32), ("rateNum", u32), ("rateDen", u32),
    ("scanline", u32), ("available", i32), ("tgtStatus", u32), ("flags", u32))
MODE = struct("MODE", ("raw", C.c_uint64 * 8))
HEADER = struct("HEADER", ("type", u32), ("size", u32), ("adapter", LUID), ("id", u32))
SOURCE_NAME = struct("SOURCE_NAME", ("header", HEADER), ("gdi", WCHAR * 32))
TARGET_NAME = struct(
    "TARGET_NAME", ("header", HEADER), ("flags", u32), ("tech", u32),
    ("maker", u16), ("product", u16), ("connector", u32),
    ("name", WCHAR * 64), ("path", WCHAR * 128))
RECT = struct("RECT", ("l", i32), ("t", i32), ("r", i32), ("b", i32))
MONITORINFOEX = struct("MONITORINFOEX", ("size", u32), ("rect", RECT), ("work", RECT),
                       ("flags", u32), ("device", WCHAR * 32))
DEVMODE = struct(
    "DEVMODE", ("device", WCHAR * 32), ("specVersion", u16), ("driverVersion", u16),
    ("size", u16), ("driverExtra", u16), ("fields", u32), ("x", i32), ("y", i32),
    ("orientation", u32), ("fixedOutput", u32), ("printer", C.c_int16 * 5),
    ("form", WCHAR * 32), ("logPixels", u16), ("bpp", u32), ("w", u32), ("h", u32),
    ("displayFlags", u32), ("frequency", u32), ("rest", u32 * 8))
PHYSICAL = struct("PHYSICAL", ("handle", C.c_void_p), ("text", WCHAR * 128), pack=1)


class WindowsBackend:
    INPUT_VCP = 0x60

    def __init__(self):
        self.user = C.WinDLL("user32", use_last_error=True)
        self.dxva = C.WinDLL("dxva2", use_last_error=True)
        try:
            C.WinDLL("shcore").SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
        self.CALLBACK = C.WINFUNCTYPE(
            i32, C.c_void_p, C.c_void_p, C.POINTER(RECT), C.c_ssize_t)
        P = C.c_void_p
        self.user.EnumDisplayMonitors.argtypes = [P, P, self.CALLBACK, C.c_ssize_t]
        self.user.GetMonitorInfoW.argtypes = [P, P]
        self.dxva.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [P, P]
        self.dxva.GetPhysicalMonitorsFromHMONITOR.argtypes = [P, u32, P]
        self.dxva.DestroyPhysicalMonitors.argtypes = [u32, P]
        self.dxva.SetVCPFeature.argtypes = [P, C.c_uint8, u32]
        self.user.SetDisplayConfig.argtypes = [u32, P, u32, P, u32]
        self.user.EnumDisplaySettingsExW.argtypes = [C.c_wchar_p, u32, P, u32]
        self.user.ChangeDisplaySettingsExW.argtypes = [C.c_wchar_p, P, P, u32, P]
        self.user.ChangeDisplaySettingsExW.restype = i32
        self.dxva.GetVCPFeatureAndVCPFeatureReply.argtypes = [P, C.c_uint8, P, P, P]

    # ---- reading
    def monitors(self):
        paths = self._active_paths()
        handles, release = self._open_ddc()
        found = []
        try:
            for path in paths:
                src = SOURCE_NAME()
                src.header = HEADER(1, C.sizeof(src), path.srcAdapter, path.srcId)
                tgt = TARGET_NAME()
                tgt.header = HEADER(2, C.sizeof(tgt), path.tgtAdapter, path.tgtId)
                if (self.user.DisplayConfigGetDeviceInfo(C.byref(src))
                        or self.user.DisplayConfigGetDeviceInfo(C.byref(tgt))):
                    continue
                physical = handles.get(src.gdi, [])
                found.append(Monitor(
                    gdi=src.gdi, name=tgt.name or "Screen", shared=len(physical) > 1,
                    input=self._read_input(physical[0]) if len(physical) == 1 else None))
        finally:
            release()
        return found

    def _active_paths(self):
        for _ in range(3):              # layout may change between the two calls
            n_paths, n_modes = u32(), u32()
            err = self.user.GetDisplayConfigBufferSizes(
                2, C.byref(n_paths), C.byref(n_modes))
            if err:
                break
            paths, modes = (PATH * n_paths.value)(), (MODE * n_modes.value)()
            err = self.user.QueryDisplayConfig(
                2, C.byref(n_paths), paths, C.byref(n_modes), modes, None)
            if err == 0:
                return list(paths[:n_paths.value])
            if err != 122:              # 122 = buffer too small, try again
                break
        raise RuntimeError(f"Windows could not list the monitors (error {err}).")

    # ---- monitor input (DDC/CI)
    def _open_ddc(self):
        """Return ({gdi name: [handles]}, function that closes them)."""
        hmonitors, handles, arrays = [], {}, []

        def collect(hmonitor, _dc, _rect, _data):
            hmonitors.append(hmonitor)
            return 1

        callback = self.CALLBACK(collect)
        self.user.EnumDisplayMonitors(None, None, callback, 0)
        for hmonitor in hmonitors:
            info = MONITORINFOEX()
            info.size = C.sizeof(info)
            count = u32()
            if not self.user.GetMonitorInfoW(hmonitor, C.byref(info)):
                continue
            if not self.dxva.GetNumberOfPhysicalMonitorsFromHMONITOR(
                    hmonitor, C.byref(count)) or not count.value:
                continue
            array = (PHYSICAL * count.value)()
            if self.dxva.GetPhysicalMonitorsFromHMONITOR(hmonitor, count.value, array):
                arrays.append(array)
                handles[info.device] = [p.handle for p in array]

        def release():
            for array in arrays:
                self.dxva.DestroyPhysicalMonitors(len(array), array)

        return handles, release

    def _read_input(self, handle):
        kind, current, maximum = i32(), u32(), u32()
        ok = self.dxva.GetVCPFeatureAndVCPFeatureReply(
            handle, self.INPUT_VCP, C.byref(kind), C.byref(current), C.byref(maximum))
        return current.value & 0xFF if ok else None

    def switch(self, gdi, code):
        handles, release = self._open_ddc()
        try:
            found = handles.get(gdi, [])
            return len(found) == 1 and bool(
                self.dxva.SetVCPFeature(found[0], self.INPUT_VCP, code))
        finally:
            release()

    def work_area(self):
        """Main screen without the taskbar: left, top, right, bottom."""
        rect = RECT()
        self.user.SystemParametersInfoW(0x30, 0, C.byref(rect), 0)
        return rect.l, rect.t, rect.r, rect.b

    # ---- extended display
    def is_extended(self):
        return self.user.GetSystemMetrics(80) > 1       # screens on the desktop

    def set_extended(self, on):
        """Returns 0 on success, otherwise a Windows error code."""
        return self.user.SetDisplayConfig(0, None, 0, None, 0x80 | (4 if on else 1))

    # ---- place of the second screen
    def screens(self):
        """{Windows name: its settings} for every screen on the desktop."""
        found = {}
        for path in self._active_paths():
            source = SOURCE_NAME()
            source.header = HEADER(1, C.sizeof(source), path.srcAdapter, path.srcId)
            mode = DEVMODE()
            mode.size = C.sizeof(mode)
            if (self.user.DisplayConfigGetDeviceInfo(C.byref(source)) == 0
                    and self.user.EnumDisplaySettingsExW(
                        source.gdi, 0xFFFFFFFF, C.byref(mode), 0)):
                found[source.gdi] = mode
        return found

    def screen_side(self):
        """'left' or 'right' of the main screen; '' if above, below or alone."""
        return side_of(self.screens())

    def set_screen_side(self, side):
        """Move the second screen. Returns 0 or a Windows error code."""
        screens = self.screens()
        for name, (x, y) in side_places(screens, side).items():
            mode = screens[name]
            mode.fields, mode.x, mode.y = 0x20, x, y        # change only the position
            error = self.user.ChangeDisplaySettingsExW(     # save now, apply below
                name, C.byref(mode), None, 0x1 | 0x10000000, None)
            if error:
                return error
        return self.user.ChangeDisplaySettingsExW(None, None, None, 0, None)


def side_of(screens):
    main = next((m for m in screens.values() if (m.x, m.y) == (0, 0)), None)
    others = [m for m in screens.values() if m is not main]
    if main and others:
        if all(m.x >= main.w for m in others):
            return "right"
        if all(m.x + m.w <= 0 for m in others):
            return "left"
    return ""


def side_places(screens, side):
    """New (x, y) for every screen except the main one, which stays at (0, 0)."""
    main = next((m for m in screens.values() if (m.x, m.y) == (0, 0)), None)
    if not main:
        return {}
    others = sorted((item for item in screens.items() if item[1] is not main),
                    key=lambda item: item[1].x)
    x = main.w if side == "right" else -sum(m.w for _, m in others)
    places = {}
    for name, m in others:
        beside = -m.h < m.y < main.h                # keep its height if it touches
        places[name] = x, m.y if beside else 0
        x += m.w
    return places


def move_screen(backend, side):
    """Put the second screen left or right. Returns '' or a message."""
    error = backend.set_screen_side(side)
    deadline = time.monotonic() + 4
    while not error and time.monotonic() < deadline:
        if backend.screen_side() == side:
            return ""
        time.sleep(0.1)
    detail = f" (error {error})" if error else ""
    return f"Windows could not move the second screen to the {side}{detail}."


class DemoBackend:
    def __init__(self):
        self.on, self.code, self.place = True, 0x11, "right"

    def screen_side(self):
        return self.place if self.on else ""

    def set_screen_side(self, side):
        self.place = side
        return 0

    def monitors(self):
        return [Monitor("demo", "DELL P2422H", False, self.code)] if self.on else []

    def switch(self, gdi, code):
        self.code = code
        return True

    def is_extended(self):
        return self.on

    def set_extended(self, on):
        self.on = on
        return 0

    def work_area(self):
        return 0, 0, 480, 360


def turn_extended(backend, on):
    """Change the extended display. Returns '' or a message for the user."""
    error = backend.set_extended(on)
    deadline = time.monotonic() + 5             # screens need a moment
    while not error and time.monotonic() < deadline:
        if backend.is_extended() == on:
            return ""
        time.sleep(0.1)
    detail = f" (error {error})" if error else ""
    return (f"Windows could not turn the extended display {'on' if on else 'off'}{detail}. "
            "Check that the second monitor is connected and on.")


def uses_dark_mode():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows"
                            r"\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "SystemUsesLightTheme")[0] == 0
    except (ImportError, OSError):
        return False


# --------------------------------------------------------- start with Windows
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def starts_with_windows():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, TITLE)
        return True
    except OSError:
        return False


def set_start_with_windows(on):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            if getattr(sys, "frozen", False):           # running as SeamlessMonitor.exe
                command = f'"{sys.executable}" --tray'
            else:
                pythonw = Path(sys.executable).with_name("pythonw.exe")
                exe = pythonw if pythonw.exists() else sys.executable
                command = f'"{exe}" "{Path(__file__).resolve()}" --tray'
            winreg.SetValueEx(key, TITLE, 0, winreg.REG_SZ, command)
        else:
            winreg.DeleteValue(key, TITLE)


def take_over_startup():
    """If an earlier version started with Windows, start this one instead."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            for name in OLD_TITLES:
                try:
                    winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                if name.lower() != TITLE.lower():       # Windows ignores capitals
                    winreg.DeleteValue(key, name)
                set_start_with_windows(True)
    except OSError:
        pass


# --------------------------------------------------------------- system tray
class Tray(threading.Thread):
    """The tray icon. It runs beside the window and reports clicks in a queue."""
    CLASS = "SeamlessMonitorTrayIcon"
    CLICK, SHOW = 0x8001, 0x8002                    # our own message numbers
    WM_CLOSE, LEFT_UP, RIGHT_UP = 0x0010, 0x0202, 0x0205

    def __init__(self, backend, events, share):
        super().__init__(daemon=True)
        self.backend, self.events, self.share, self.hwnd = backend, events, share, None
        self.ready = threading.Event()
        self.user = self.load_user32()
        self.shell = C.WinDLL("shell32")
        self.shell.Shell_NotifyIconW.argtypes = [u32, C.c_void_p]

    @staticmethod
    def load_user32():
        user, P = C.WinDLL("user32", use_last_error=True), C.c_void_p
        word, long = C.c_size_t, C.c_ssize_t
        user.DefWindowProcW.argtypes = [P, u32, word, long]
        user.DefWindowProcW.restype = long
        user.CreateWindowExW.argtypes = [u32, C.c_wchar_p, C.c_wchar_p, u32, i32, i32, i32,
                                         i32, P, P, P, P]
        user.CreateWindowExW.restype = P
        user.FindWindowW.argtypes = [C.c_wchar_p, C.c_wchar_p]
        user.FindWindowW.restype = P
        user.PostMessageW.argtypes = [P, u32, word, long]
        user.CreateIconFromResourceEx.argtypes = [C.c_char_p, u32, i32, u32, i32, i32, u32]
        user.CreateIconFromResourceEx.restype = P
        user.CreatePopupMenu.restype = P
        user.AppendMenuW.argtypes = [P, u32, word, C.c_wchar_p]
        user.TrackPopupMenu.argtypes = [P, u32, i32, i32, i32, P, P]
        user.DestroyMenu.argtypes = [P]
        user.SetForegroundWindow.argtypes = [P]
        user.GetMessageW.argtypes = [P, P, u32, u32]
        user.DispatchMessageW.argtypes = [P]
        return user

    @classmethod
    def show_running_copy(cls):
        """If the app is already in the tray, open its panel and return True."""
        user = cls.load_user32()
        hwnd = user.FindWindowW(cls.CLASS, None)
        if not hwnd:
            return False
        user.AllowSetForegroundWindow(0xFFFFFFFF)
        return bool(user.PostMessageW(hwnd, cls.SHOW, 0, 0))

    def run(self):
        P = C.c_void_p
        Procedure = C.WINFUNCTYPE(C.c_ssize_t, P, u32, C.c_size_t, C.c_ssize_t)
        WindowClass = struct(
            "WNDCLASSW", ("style", u32), ("proc", Procedure), ("extra1", i32), ("extra2", i32),
            ("instance", P), ("icon", P), ("cursor", P), ("brush", P),
            ("menu", C.c_wchar_p), ("name", C.c_wchar_p))
        NotifyIcon = struct(
            "NOTIFYICONDATAW", ("size", u32), ("hwnd", P), ("id", u32), ("flags", u32),
            ("message", u32), ("icon", P), ("tip", WCHAR * 128), ("state", u32), ("mask", u32),
            ("info", WCHAR * 256), ("version", u32), ("title", WCHAR * 64), ("infoFlags", u32),
            ("guid", C.c_uint8 * 16), ("balloon", P))
        Message = struct("MSG", ("hwnd", P), ("message", u32), ("w", C.c_size_t),
                         ("l", C.c_ssize_t), ("time", u32), ("x", i32), ("y", i32),
                         ("private", u32))

        self.procedure = Procedure(self.on_message)         # must stay alive
        window = WindowClass(proc=self.procedure, name=self.CLASS)
        self.user.RegisterClassW(C.byref(window))
        self.hwnd = self.user.CreateWindowExW(
            0, self.CLASS, TITLE, 0, 0, 0, 0, 0, None, None, None, None)
        # Windows sends this when the taskbar restarts, and the icon must return.
        self.taskbar_created = self.user.RegisterWindowMessageW("TaskbarCreated")

        size = self.user.GetSystemMetrics(49) or 16         # small icon size
        picture = windows_icon(logo_pixels(size), size)
        icon = self.user.CreateIconFromResourceEx(
            picture, len(picture), 1, 0x00030000, size, size, 0)
        self.data = NotifyIcon(hwnd=self.hwnd, id=1, flags=0x1 | 0x2 | 0x4,
                               message=self.CLICK, icon=icon, tip=TITLE)
        self.data.size = C.sizeof(self.data)
        self.added = bool(self.shell.Shell_NotifyIconW(0, C.byref(self.data)))
        self.ready.set()

        message = Message()
        while self.user.GetMessageW(C.byref(message), None, 0, 0) > 0:
            self.user.DispatchMessageW(C.byref(message))

    def on_message(self, hwnd, message, w, l):
        if message == self.CLICK and l & 0xFFFF == self.LEFT_UP:
            self.events.put("panel")
        elif message == self.SHOW:
            self.events.put("open")
        elif message == self.CLICK and l & 0xFFFF == self.RIGHT_UP:
            self.show_menu(hwnd)
        elif message == self.WM_CLOSE:
            self.shell.Shell_NotifyIconW(2, C.byref(self.data))     # remove icon
            self.user.PostQuitMessage(0)
        elif message == getattr(self, "taskbar_created", None):
            self.shell.Shell_NotifyIconW(0, C.byref(self.data))
        else:
            return self.user.DefWindowProcW(hwnd, message, w, l)
        return 0

    def show_menu(self, hwnd):
        line, checked = 0x800, 0x8
        items = [
            (0, f"Open {TITLE}", "open"),
            (line, None, ""),
            (checked if self.backend.is_extended() else 0, "Extended display", "extended"),
            (checked if self.share.on else 0, "Mouse and keyboard sharing", "share"),
            (0, "Connect two PCs...", "setup"),
            (line, None, ""),
            (checked if starts_with_windows() else 0, "Start with Windows", "startup"),
            (line, None, ""),
            (0, "Exit", "exit")]
        menu = self.user.CreatePopupMenu()
        for number, (flags, text, _) in enumerate(items, 1):
            self.user.AppendMenuW(menu, flags, number, text)
        point = (i32 * 2)()
        self.user.GetCursorPos(point)
        self.user.SetForegroundWindow(hwnd)     # so a click elsewhere closes it
        chosen = self.user.TrackPopupMenu(menu, 0x100 | 0x80, point[0], point[1], 0, hwnd, None)
        self.user.PostMessageW(hwnd, 0, 0, 0)
        self.user.DestroyMenu(menu)
        if chosen:
            self.events.put(items[chosen - 1][2])

    def notify(self, title, text):
        """Show a Windows notification."""
        self.data.flags, self.data.infoFlags = 0x10, 1
        self.data.title, self.data.info = title, text[:250]
        self.shell.Shell_NotifyIconW(1, C.byref(self.data))
        self.data.flags = 0x1 | 0x2 | 0x4               # as before, for a new taskbar

    def close(self):
        self.user.PostMessageW(self.hwnd, self.WM_CLOSE, 0, 0)


# ------------------------------------------------------------------ settings
CONFIG = Path(os.environ.get("APPDATA", str(Path.home()))) / "SeamlessMonitor.json"


def protect(data, undo=False):
    """Encrypt for this Windows user only (DPAPI), or decrypt with undo."""
    blob = struct("BLOB", ("size", u32), ("data", C.c_void_p))
    buffer = C.create_string_buffer(data, len(data))
    source, result = blob(len(data), C.addressof(buffer)), blob()
    crypt = C.WinDLL("crypt32")
    call = crypt.CryptUnprotectData if undo else crypt.CryptProtectData
    if not call(C.byref(source), None, None, None, None, 1, C.byref(result)):
        raise OSError("Windows could not protect the pairing code.")
    try:
        return C.string_at(result.data, result.size)
    finally:
        free = C.WinDLL("kernel32").LocalFree
        free.argtypes = [C.c_void_p]
        free(result.data)


def load_config():
    """The settings, or those of an earlier version."""
    for file in (CONFIG, *(CONFIG.with_name(f"{name}.json") for name in OLD_TITLES)):
        try:
            config = json.loads(file.read_text(encoding="utf-8"))
            config["secret"] = protect(base64.b64decode(config["secret"]), undo=True)
            return config
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return {}


def save_config(config):
    data = dict(config, secret=base64.b64encode(protect(config["secret"])).decode())
    CONFIG.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ------------------------------------------------------------- pairing code
def make_code(address, secret):
    """Address (4 bytes) + secret (10) + check (1) as 24 letters and digits."""
    data = socket.inet_aton(address) + secret
    data += hashlib.blake2b(data, digest_size=1).digest()
    text = base64.b32encode(data).decode()
    return "-".join(text[i:i + 4] for i in range(0, 24, 4))


def read_code(text):
    """Return (address, secret), or raise ValueError."""
    text = "".join(ch for ch in text.upper() if ch.isalnum())
    text = text.replace("0", "O").replace("1", "I").replace("8", "B")
    try:
        data = base64.b32decode(text)
    except ValueError:
        data = b""
    if len(data) != 15 or hashlib.blake2b(data[:14], digest_size=1).digest() != data[14:]:
        raise ValueError("This code is not complete or has a typing mistake.")
    return socket.inet_ntoa(data[:4]), data[4:14]


def own_address():
    """This PC's address on the local network. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))
            return probe.getsockname()[0]
        except OSError:
            return socket.gethostbyname(socket.gethostname())


# ------------------------------------------------------- encrypted connection
class WrongCode(Exception):
    pass


class Channel:
    """Encrypted, authenticated messages over one TCP connection.

    Both sides send a random number. Together with the secret pairing code it
    gives new keys for each connection and direction. Each message is
    encrypted (with a SHAKE-256 key stream) and then signed (keyed BLAKE2b),
    with a running number so that nothing can be repeated.
    """
    MAGIC = b"VSW3"
    LARGEST = 61000                                     # bytes in one message

    def __init__(self, sock, secret, is_host):
        self.sock, self.sent, self.received = sock, 0, 0
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)  # short waiting line
        sock.settimeout(4)
        mine = secrets.token_bytes(16)
        sock.sendall(self.MAGIC + mine)
        greeting = self.read(20)
        if greeting[:4] != self.MAGIC:
            error = ConnectionError()
            error.note = "Use the same SeamlessMonitor file on both PCs"
            raise error
        theirs = greeting[4:]
        numbers = mine + theirs if is_host else theirs + mine
        host_key, guest_key = (
            hashlib.blake2b(name + numbers, key=secret, digest_size=64).digest()
            for name in (b"host", b"guest"))
        self.out_key, self.in_key = (
            (host_key, guest_key) if is_host else (guest_key, host_key))

    def read(self, size):
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise ConnectionError("The other PC closed the connection.")
            data += part
        return data

    @staticmethod
    def crypt(key, number, data):
        stream = hashlib.shake_256(key[:32] + binary.pack(">Q", number)).digest(len(data))
        mixed = int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")
        return mixed.to_bytes(len(data), "big")

    @staticmethod
    def sign(key, number, data):
        return hashlib.blake2b(binary.pack(">QH", number, len(data)) + data,
                               key=key[32:], digest_size=16).digest()

    def send(self, data):
        secret = self.crypt(self.out_key, self.sent, data)
        self.sock.sendall(binary.pack(">H", len(secret)) + secret
                          + self.sign(self.out_key, self.sent, secret))
        self.sent += 1

    def receive(self):
        size, = binary.unpack(">H", self.read(2))
        if size > self.LARGEST:
            raise WrongCode
        secret, signature = self.read(size), self.read(16)
        if not hmac.compare_digest(signature, self.sign(self.in_key, self.received, secret)):
            raise WrongCode
        data = self.crypt(self.in_key, self.received, secret)
        self.received += 1
        return data

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


# --------------------------------------------- reading and typing on Windows
MOUSE_KEYS = {1: (0x2, 0x4, 0), 2: (0x8, 0x10, 0), 4: (0x20, 0x40, 0),  # left right middle
              5: (0x80, 0x100, 1), 6: (0x80, 0x100, 2)}                  # two side buttons


class Desk:
    """Watches the real mouse and keyboard, and moves/types for the other PC."""
    SKIP = 0x01                     # mouse events made by programs
    SKIP_KEY = 0x10                 # keys made by programs

    def __init__(self, share):
        self.share, self.thread_id = share, 0
        self.area, self.measured = (0, 0, 0, 0), -1.0
        P = C.c_void_p
        self.user = C.WinDLL("user32", use_last_error=True)
        self.kernel = C.WinDLL("kernel32")
        self.kernel.GetModuleHandleW.argtypes = [C.c_wchar_p]
        self.kernel.GetModuleHandleW.restype = P
        self.HOOK = C.WINFUNCTYPE(C.c_ssize_t, i32, C.c_size_t, C.c_ssize_t)
        self.user.SetWindowsHookExW.argtypes = [i32, self.HOOK, P, u32]
        self.user.SetWindowsHookExW.restype = P
        self.user.CallNextHookEx.argtypes = [P, i32, C.c_size_t, C.c_ssize_t]
        self.user.CallNextHookEx.restype = C.c_ssize_t
        self.user.UnhookWindowsHookEx.argtypes = [P]
        self.user.GetMessageW.argtypes = [P, P, u32, u32]
        self.user.PostThreadMessageW.argtypes = [u32, u32, C.c_size_t, C.c_ssize_t]
        self.user.GetAsyncKeyState.restype = C.c_int16
        self.Point = struct("POINT", ("x", i32), ("y", i32))
        self.user.MonitorFromPoint.argtypes = [self.Point, u32]
        self.user.MonitorFromPoint.restype = P
        self.MouseInfo = struct("MSLL", ("x", i32), ("y", i32), ("data", u32), ("flags", u32),
                                ("time", u32), ("extra", C.c_size_t))
        self.KeyInfo = struct("KBDLL", ("vk", u32), ("scan", u32), ("flags", u32),
                              ("time", u32), ("extra", C.c_size_t))
        mouse = struct("MOUSEINPUT", ("dx", i32), ("dy", i32), ("data", u32), ("flags", u32),
                       ("time", u32), ("extra", C.c_size_t))
        key = struct("KEYBDINPUT", ("vk", u16), ("scan", u16), ("flags", u32),
                     ("time", u32), ("extra", C.c_size_t))
        either = type("EITHER", (C.Union,), {"_fields_": [("mouse", mouse), ("key", key)]})
        self.Input = struct("INPUT", ("type", u32), ("u", either))
        self.user.SendInput.argtypes = [u32, P, i32]

    def exact_pixels(self):
        """Use real pixels in this thread, also with different display scales."""
        try:
            call = self.user.SetThreadDpiAwarenessContext
            call.argtypes, call.restype = [C.c_void_p], C.c_void_p
            call(C.c_void_p(-4))
        except AttributeError:                          # before Windows 10 1607
            pass

    # ---- watching
    def start(self):
        ready = threading.Event()
        threading.Thread(target=self.watch, args=(ready,), daemon=True).start()
        ready.wait(3)
        if not self.thread_id:
            raise OSError("Windows did not allow reading the mouse and keyboard.")

    def watch(self, ready):
        self.exact_pixels()
        module = self.kernel.GetModuleHandleW(None)
        calls = self.HOOK(self.on_mouse), self.HOOK(self.on_key)    # must stay alive
        hooks = [self.user.SetWindowsHookExW(kind, call, module, 0)
                 for kind, call in zip((14, 13), calls)]
        if all(hooks):
            self.thread_id = self.kernel.GetCurrentThreadId()
        ready.set()
        message = C.create_string_buffer(64)
        while self.thread_id and self.user.GetMessageW(message, None, 0, 0) > 0:
            pass
        for hook in filter(None, hooks):
            self.user.UnhookWindowsHookEx(hook)

    def stop(self):
        if self.thread_id:
            self.user.PostThreadMessageW(self.thread_id, 0x12, 0, 0)

    def on_mouse(self, code, message, address):
        if code == 0:
            info = self.MouseInfo.from_address(address)
            if not info.flags & self.SKIP and self.mouse_event(message, info):
                return 1
        return self.user.CallNextHookEx(None, code, message, address)

    def mouse_event(self, message, info):
        high = info.data >> 16
        if message == 0x200:
            return self.share.on_move(info.x, info.y)
        if message in (0x20A, 0x20E):                   # wheel, sideways wheel
            return self.share.on_wheel(high - 65536 if high > 32767 else high, message == 0x20E)
        for down, number in ((0x201, 1), (0x204, 2), (0x207, 4), (0x20B, 4 + high)):
            if message in (down, down + 1):
                return self.share.on_key(number, 0, 0, message == down)
        return False

    def on_key(self, code, message, address):
        if code == 0:
            info = self.KeyInfo.from_address(address)
            if (not info.flags & self.SKIP_KEY and self.share.on_key(
                    info.vk, info.scan & 0xFFFF, info.flags & 1, not info.flags & 0x80)):
                return 1
        return self.user.CallNextHookEx(None, code, message, address)

    # ---- asking and acting
    def bounds(self):
        """All screens together: left, top, right, bottom."""
        now = time.monotonic()
        if now - self.measured > 0.5:           # asked at every mouse movement
            left, top, width, height = (self.user.GetSystemMetrics(n) for n in (76, 77, 78, 79))
            self.area, self.measured = (left, top, left + width, top + height), now
        return self.area

    def is_down(self, vk):
        return self.user.GetAsyncKeyState(vk) < 0

    def park(self):
        """Put the pointer in the middle of the main screen; return the place."""
        x, y = self.user.GetSystemMetrics(0) // 2, self.user.GetSystemMetrics(1) // 2
        self.user.SetCursorPos(x, y)
        return x, y

    def place(self, x, y):
        self.user.SetCursorPos(x, y)

    def on_screen(self, x, y):
        return bool(self.user.MonitorFromPoint(self.Point(x, y), 0))

    def send_mouse(self, flags, dx=0, dy=0, data=0):
        item = self.Input(type=0)
        item.u.mouse.dx, item.u.mouse.dy = dx, dy
        item.u.mouse.data, item.u.mouse.flags = data & 0xFFFFFFFF, flags
        self.user.SendInput(1, C.byref(item), C.sizeof(item))

    def move(self, x, y):
        left, top, right, bottom = self.bounds()
        width, height = right - left, bottom - top
        self.send_mouse(0x1 | 0x4000 | 0x8000, ((x - left) * 65536 + width // 2) // width,
                        ((y - top) * 65536 + height // 2) // height)

    def wheel(self, amount, sideways):
        self.send_mouse(0x1000 if sideways else 0x800, data=amount)

    def key(self, vk, scan, extended, down):
        if vk in MOUSE_KEYS:
            press, release, data = MOUSE_KEYS[vk]
            self.send_mouse(press if down else release, data=data)
            return
        item = self.Input(type=1)
        item.u.key.vk, item.u.key.scan = vk, scan
        item.u.key.flags = (1 if extended else 0) | (0 if down else 2)
        self.user.SendInput(1, C.byref(item), C.sizeof(item))


# ------------------------------------------------------------ copy and paste
class Clipboard:
    """Sends what is copied here, and puts here what is copied on the other PC."""
    TEXT, PICTURE, FILES = 13, 8, 15                    # Windows format numbers
    LIMIT = 50_000_000                                  # bytes, before packing

    def __init__(self, share):
        self.share, self.arrived, self.running = share, queue.Queue(), False
        P = C.c_void_p
        self.user = user = C.WinDLL("user32", use_last_error=True)
        self.kernel = kernel = C.WinDLL("kernel32", use_last_error=True)
        user.CreateWindowExW.argtypes = [u32, C.c_wchar_p, C.c_wchar_p, u32, i32, i32, i32,
                                         i32, P, P, P, P]
        user.CreateWindowExW.restype = P
        user.DestroyWindow.argtypes = [P]
        user.PeekMessageW.argtypes = [P, P, u32, u32, u32]
        user.DispatchMessageW.argtypes = [P]
        user.OpenClipboard.argtypes = [P]
        user.GetClipboardData.restype = P
        user.SetClipboardData.argtypes, user.SetClipboardData.restype = [u32, P], P
        kernel.GlobalAlloc.argtypes, kernel.GlobalAlloc.restype = [u32, C.c_size_t], P
        kernel.GlobalLock.argtypes, kernel.GlobalLock.restype = [P], P
        kernel.GlobalUnlock.argtypes = kernel.GlobalFree.argtypes = [P]
        kernel.GlobalSize.argtypes, kernel.GlobalSize.restype = [P], C.c_size_t
        # Password managers mark secrets with these. They stay on this PC.
        self.private = [user.RegisterClipboardFormatW(name) for name in (
            "ExcludeClipboardContentFromMonitorProcessing", "Clipboard Viewer Ignore")]
        self.effect = user.RegisterClipboardFormatW("Preferred DropEffect")
        self.history = user.RegisterClipboardFormatW("CanIncludeInClipboardHistory")

    def start(self):
        self.running = True
        threading.Thread(target=self.watch, daemon=True).start()

    def stop(self):
        self.running = False

    def watch(self):
        # Windows wants a window as the owner of copied data; this one is hidden.
        self.window = self.user.CreateWindowExW(
            0, "STATIC", None, 0, 0, 0, 0, 0, C.c_void_p(-3), None, None, None)
        message = C.create_string_buffer(64)
        seen = self.user.GetClipboardSequenceNumber()
        while self.running:
            while self.user.PeekMessageW(message, None, 0, 0, 1):
                self.user.DispatchMessageW(message)
            try:
                kind, data = self.arrived.get_nowait()
            except queue.Empty:
                now = self.user.GetClipboardSequenceNumber()
                if now != seen:
                    seen = now
                    found = self.share.clipboard_on and self.read()
                    if found and found[0] == b"F":
                        self.share.send_files(found[1])
                    elif found:
                        self.share.send_copy(*found)
            else:
                if self.arrived.empty():                # only the newest matters
                    self.write(kind, data)
                    seen = self.user.GetClipboardSequenceNumber()
            time.sleep(0.1)
        self.user.DestroyWindow(self.window)

    def open(self):
        for _ in range(10):                             # another program may use it
            if self.user.OpenClipboard(self.window):
                return True
            time.sleep(0.03)
        return False

    def get(self, kind):
        handle = self.user.GetClipboardData(kind)
        address = handle and self.kernel.GlobalLock(handle)
        if not address:
            return b""
        try:
            size = self.kernel.GlobalSize(handle)
            return C.string_at(address, size) if size <= self.LIMIT else b""
        finally:
            self.kernel.GlobalUnlock(handle)

    def read(self):
        """Return (kind, data), or None if there is nothing to share."""
        if not self.open():
            return None
        try:
            has = self.user.IsClipboardFormatAvailable
            if any(has(kind) for kind in self.private):
                return None
            if has(self.history) and self.get(self.history)[:4] == bytes(4):
                return None
            if has(self.FILES):
                data = self.get(self.FILES)
                start = int.from_bytes(data[:4], "little")
                names = data[start:].decode("utf-16-le", "replace").split("\0\0")[0]
                return (b"F", names.split("\0")) if names else None
            if has(self.TEXT):
                text = self.get(self.TEXT).decode("utf-16-le", "replace").split("\0")[0]
                return (b"T", text.encode("utf-8", "replace")) if text else None
            if has(self.PICTURE):
                data = self.get(self.PICTURE)
                return (b"I", data) if data else None
            return None
        finally:
            self.user.CloseClipboard()

    def write(self, kind, content):
        """Content: packed data, or for files (b"F") the list of paths."""
        if kind == b"F":
            names = "\0".join(content) + "\0\0"
            formats = {self.FILES: binary.pack("<IiiII", 20, 0, 0, 0, 1) + names.encode("utf-16-le"),
                       self.effect: binary.pack("<I", 1)}               # 1 = copy
        else:
            try:
                unpack = zlib.decompressobj()
                data = unpack.decompress(content, self.LIMIT)
            except zlib.error:
                return
            if unpack.unconsumed_tail or not data:      # larger than allowed
                return
            formats = {self.PICTURE: data}
            if kind == b"T":
                text = data.decode("utf-8", "replace") + "\0"
                formats = {self.TEXT: text.encode("utf-16-le")}
        if not self.open():
            return
        try:
            self.user.EmptyClipboard()
            for number, data in formats.items():
                memory = self.kernel.GlobalAlloc(0x2, len(data))
                address = memory and self.kernel.GlobalLock(memory)
                if address:
                    C.memmove(address, data, len(data))
                    self.kernel.GlobalUnlock(memory)
                    if not self.user.SetClipboardData(number, memory):
                        self.kernel.GlobalFree(memory)
        finally:
            self.user.CloseClipboard()


# ------------------------------------------------------------------- files
class Outgoing(threading.Thread):
    """Reads copied files beside the rest, so that a slow disk stops nothing."""

    def __init__(self, share, paths):
        super().__init__(daemon=True)
        self.share, self.paths = share, [Path(path) for path in paths]
        self.parts, self.cancelled = queue.Queue(16), threading.Event()
        self.sent, self.total = 0, 0

    def put(self, part):
        while not self.cancelled.is_set():
            try:
                self.parts.put(part, timeout=0.2)
                return
            except queue.Full:
                pass
        raise InterruptedError

    def entries(self):
        """Yield (path, name on the other PC, is a folder); links are skipped."""
        for top in self.paths:
            if top.is_symlink():
                continue
            yield top, top.name, top.is_dir()
            if top.is_dir():
                for folder, folders, files in os.walk(top):
                    folder = Path(folder)
                    folders[:] = [name for name in folders if not (folder / name).is_symlink()]
                    for name, is_dir in ([(n, True) for n in folders]
                                         + [(n, False) for n in files]):
                        path = folder / name
                        if not path.is_symlink():
                            yield path, path.relative_to(top.parent).as_posix(), is_dir

    def run(self):
        try:
            entries = []
            for entry in self.entries():
                if self.cancelled.is_set():
                    return
                self.total += 0 if entry[2] else entry[0].stat().st_size
                entries.append(entry)
                if self.total > FILE_LIMIT:
                    self.share.tell(f"Too large to send (limit {FILE_LIMIT // 1_000_000_000} GB)")
                    self.share.outgoing = None
                    return
            self.put(b"F" + binary.pack(">Q", self.total))
            for path, name, is_dir in entries:
                self.put(b"N" + binary.pack(">Bd", is_dir, path.stat().st_mtime)
                         + name.encode("utf-8", "surrogatepass"))
                if not is_dir:
                    with open(path, "rb") as file:
                        for data in iter(lambda: file.read(PART), b""):
                            self.put(b"B" + data)
            self.put(b"Z")
        except InterruptedError:
            pass
        except OSError as error:
            self.share.tell(f"Could not read {Path(error.filename or 'a file').name}")
            try:
                self.put(b"X")
            except InterruptedError:
                pass


class Inbox:
    """Files that are arriving. They wait in the Temp folder to be pasted."""
    HOME = Path(tempfile.gettempdir()) / "SeamlessMonitor"
    BAD_NAMES = ({"CON", "PRN", "AUX", "NUL"}
                 | {name + str(n) for name in ("COM", "LPT") for n in range(1, 10)})

    def __init__(self, total):
        if total > FILE_LIMIT:
            raise OSError("The files are too large")
        self.HOME.mkdir(parents=True, exist_ok=True)
        # Keep the copy before this one: it may still be being pasted.
        for old in sorted(self.HOME.iterdir(), key=lambda path: path.name)[:-1]:
            shutil.rmtree(old, ignore_errors=True)
        if shutil.disk_usage(self.HOME).free < total + 500_000_000:
            raise OSError("Not enough free disk space for the files")
        self.folder = self.HOME / f"{time.time_ns():020d}"
        self.folder.mkdir()
        self.total, self.done, self.file, self.times = total, 0, None, []

    def place(self, name):
        """A safe path inside the folder, whatever the name says."""
        parts = name.split("/")
        for part in parts:
            if (not part or part[-1] in ". " or any(ch in '<>:"\\|?*' or ch < " " for ch in part)
                    or part.split(".")[0].strip().upper() in self.BAD_NAMES):
                raise OSError(f"This file name is not allowed: {part[:40]}")
        return self.folder.joinpath(*parts)

    def begin(self, rest):
        self.end_file()
        is_dir, changed = binary.unpack(">Bd", rest[:9])
        path = self.place(rest[9:].decode("utf-8", "surrogatepass"))
        self.times.append((path, changed))
        if is_dir:
            path.mkdir(exist_ok=True)
        else:
            self.file = open(path, "xb")

    def add(self, data):
        self.done += len(data)
        if self.done > FILE_LIMIT or not self.file:
            raise OSError("The files are too large")
        self.file.write(data)

    def end_file(self):
        if self.file:
            self.file.close()
            self.file = None

    def finish(self):
        """Close everything and return the paths to paste."""
        self.end_file()
        for path, changed in reversed(self.times):
            try:
                os.utime(path, (changed, changed))
            except (OSError, OverflowError, ValueError):
                pass
        return [str(path) for path in sorted(self.folder.iterdir())]

    def drop(self):
        self.end_file()
        shutil.rmtree(self.folder, ignore_errors=True)


# ------------------------------------------------- sharing mouse and keyboard
class Share:
    """Lets the mouse and keyboard of one PC work on the other one too.

    HERE:   the mouse and keyboard work on this PC (normal).
    AWAY:   they work on the other PC. Nothing reaches this PC.
    GUEST:  the other PC's mouse and keyboard work here.
    """
    HERE, AWAY, GUEST = "here", "away", "guest"
    HOTKEY = 0x4B                                       # Ctrl + Alt + K
    CTRL, ALT = (0x11, 0xA2, 0xA3), (0x12, 0xA4, 0xA5)

    def __init__(self, config, changed, make_desk=None, make_clipboard=None):
        self.config, self.changed = config, changed     # changed() after news
        self.make_desk = make_desk or Desk
        self.files_ready = lambda count: None           # called when files can be pasted
        self.make_clipboard = make_clipboard or Clipboard
        self.clipboard = None
        self.lock = threading.RLock()
        self.quit = self.channel = self.server = self.desk = None
        self.status, self.connected, self.other = "Off", False, ""
        self.reset()

    def reset(self):
        self.state, self.outbox = self.HERE, queue.Queue()
        self.held, self.sent_down, self.swallow = set(), {}, set()
        self.here_down, self.guest_down = set(), {}
        self.parked, self.pointer, self.since = (0, 0), [0, 0], 0.0
        self.copies = collections.deque()               # parts of a copy to send
        self.incoming = None                            # [kind, size, bytes so far]
        self.outgoing = self.inbox = None               # files
        self.copy_text, self.told = "", 0.0             # progress for the panel

    # ---- settings
    @property
    def on(self):
        return self.quit is not None

    @property
    def paired(self):
        return bool(self.config.get("secret"))

    @property
    def side(self):
        """Where the other PC is: left or right of this one."""
        return self.config.get("side", "right")

    def save(self):
        if self.paired:
            save_config(self.config)

    def set_side(self, side, tell=True):
        self.config["side"] = side
        self.save()
        if tell and self.connected:
            self.outbox.put(b"S" + (b"L" if side == "right" else b"R"))
        self.changed()

    def pair_as_host(self):
        """Make a new code. The old one stops working."""
        self.config.update(role="host", secret=secrets.token_bytes(10))
        self.start()

    def pair_with(self, text):
        address, secret = read_code(text)
        self.config.update(role="guest", secret=secret, address=address, name="")
        self.start()

    def code(self):
        if self.paired and self.config.get("role") == "host":
            return make_code(own_address(), self.config["secret"])
        return ""

    # ---- copy and paste
    @property
    def clipboard_on(self):
        return self.config.get("clipboard", True)

    def toggle_clipboard(self):
        self.config["clipboard"] = not self.clipboard_on
        self.save()
        self.changed()

    def send_copy(self, kind, data):
        """Queue a copy in small parts. A newer copy replaces an older one."""
        self.cancel_files()
        data = zlib.compress(data, 1)
        parts = [b"C" + kind + binary.pack(">I", len(data))]
        parts += [b"D" + data[i:i + PART] for i in range(0, len(data), PART)]
        self.copies = collections.deque(parts)

    def send_files(self, paths):
        self.cancel_files()
        self.copies = collections.deque()
        self.outgoing = Outgoing(self, paths)
        self.outgoing.start()

    def cancel_files(self):
        if self.outgoing:
            self.outgoing.cancelled.set()
            self.outgoing = None
            self.tell("")

    def tell(self, text, often=False):
        """Show the progress of a copy; often=True limits how often."""
        now = time.monotonic()
        if text != self.copy_text and (not often or now - self.told > 0.3):
            self.copy_text, self.told = text, now
            self.changed()

    @staticmethod
    def percent(done, total):
        return f"{min(99, done * 100 // max(1, total))}%"

    def next_part(self):
        """The next part of a copy to send, or None."""
        if self.copies:
            try:
                return self.copies.popleft()
            except IndexError:
                return None
        files = self.outgoing
        if files:
            try:
                part = files.parts.get_nowait()
            except queue.Empty:
                return None
            if part[:1] == b"B":
                files.sent += len(part) - 1
                self.tell(f"Sending files... {self.percent(files.sent, files.total)}", often=True)
            elif part in (b"Z", b"X"):
                self.outgoing = None
                if part == b"Z":
                    self.tell("Files sent")
            return part
        return None

    def receive_copy(self, kind, rest):
        if kind in (b"C", b"F"):                        # a new copy replaces the last
            self.incoming = None
            self.drop_inbox()
        if kind == b"C":
            size, = binary.unpack(">I", rest[1:])
            if size <= Clipboard.LIMIT:
                self.incoming = [rest[:1], size, bytearray()]
        elif kind == b"D" and self.incoming:
            name, size, data = self.incoming
            data += rest
            if len(data) >= size:
                self.incoming = None
                if self.clipboard_on:
                    self.tell("")
                    self.clipboard.arrived.put((name, bytes(data)))
        elif kind in (b"F", b"N", b"B", b"Z", b"X"):
            try:
                self.receive_files(kind, rest)
            except (OSError, ValueError, binary.error) as error:
                self.drop_inbox()
                self.tell(f"Files not received: {getattr(error, 'strerror', '') or error}")

    def receive_files(self, kind, rest):
        if kind == b"F":
            if self.clipboard_on:
                self.inbox = Inbox(*binary.unpack(">Q", rest))
                self.tell("Receiving files...")
        elif not self.inbox:
            return
        elif kind == b"N":
            self.inbox.begin(rest)
        elif kind == b"B":
            self.inbox.add(rest)
            self.tell(f"Receiving files... {self.percent(self.inbox.done, self.inbox.total)}",
                      often=True)
        elif kind == b"X":
            self.drop_inbox()
            self.tell("The other PC could not read a file")
        else:
            paths, self.inbox = self.inbox.finish(), None
            if paths:
                self.clipboard.arrived.put((b"F", paths))
                self.tell("Files ready to paste")
                self.files_ready(len(paths))

    def drop_inbox(self):
        if self.inbox:
            self.inbox.drop()
            self.inbox = None

    # ---- connection
    def start(self):
        self.stop()
        self.config["on"] = True
        self.save()
        self.quit = threading.Event()
        self.say("Starting...")
        threading.Thread(target=self.run, args=(self.quit,), daemon=True).start()

    def stop(self):
        if self.quit:
            self.quit.set()
            self.quit = None
        for part in (self.channel, self.server):
            if part:
                part.close()
        self.server = None
        self.say("Off")

    def switch_off(self):
        self.config["on"] = False
        self.save()
        self.stop()

    def say(self, status):
        self.status = status
        self.changed()

    def run(self, quit_now):
        while not quit_now.is_set():
            problem = ""
            try:
                sock = self.wait_for_guest(quit_now) if self.config["role"] == "host" \
                    else self.call_host()
                if sock:
                    self.serve(sock, quit_now)
            except WrongCode:
                problem = "The code does not match the other PC"
            except OSError as error:
                problem = getattr(error, "note", "") or (
                    "Connection lost" if self.config["role"] == "host"
                    else "Looking for the other PC...")
            if problem and not quit_now.is_set():
                self.say(problem)
            quit_now.wait(2 if problem else 0.1)

    def wait_for_guest(self, quit_now):
        if not self.server:                     # stays open between connections
            server = socket.socket()
            if sys.platform != "win32":
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                server.bind(("0.0.0.0", PORT))
                server.listen(1)
            except OSError as error:
                server.close()
                error.note = f"Port {PORT} is used by another program"
                raise
            server.settimeout(0.5)
            self.server = server
        server = self.server
        if "code" not in self.status:
            self.say("Waiting for the other PC...")
        while not quit_now.is_set():
            try:
                sock, (address, _) = server.accept()
            except socket.timeout:
                continue
            if ipaddress.ip_address(address).is_private:    # local network only
                return sock
            sock.close()

    def call_host(self):
        for target in (self.config.get("address"), self.config.get("name")):
            if target:
                try:
                    return socket.create_connection((target, PORT), timeout=3)
                except OSError as error:
                    problem = error
        raise problem

    def serve(self, sock, quit_now):
        is_host = self.config["role"] == "host"
        try:
            channel = Channel(sock, self.config["secret"], is_host)
            channel.send(b"H" + (b"L" if self.side == "right" else b"R")
                         + socket.gethostname()[:60].encode())
            hello = channel.receive()                   # proves the same code
        except BaseException:
            sock.close()
            raise
        if quit_now.is_set():
            channel.close()
            return
        self.reset()
        self.channel, self.other = channel, hello[2:].decode(errors="replace")
        if not is_host:
            self.config.update(name=self.other, address=sock.getpeername()[0])
            self.set_side("left" if hello[1:2] == b"L" else "right", tell=False)
        desk = self.desk = self.make_desk(self)
        clipboard = self.clipboard = self.make_clipboard(self)
        try:
            desk.start()
            clipboard.start()
            desk.exact_pixels()
            self.connected = True
            self.say(f"Connected to {self.other}")
            threading.Thread(target=self.sender, args=(channel, self.outbox), daemon=True).start()
            while not quit_now.is_set():
                self.on_message(channel.receive())
        finally:
            self.connected = False
            with self.lock:
                if self.state == self.AWAY:
                    self.come_back(0.5)
                self.guest_leaves()
            desk.stop()
            clipboard.stop()
            self.cancel_files()
            self.drop_inbox()
            self.copy_text = ""
            self.outbox.put(None)
            channel.close()
            self.channel = None
            self.changed()

    def sender(self, channel, outbox):
        """Send what is waiting; join small moves so that nothing lags.
        Parts of a copy only go out while the mouse and keyboard are quiet."""
        message, last = b"", time.monotonic()
        try:
            while message is not None:
                busy = bool(self.copies or self.outgoing)
                try:
                    message = outbox.get_nowait() if busy else outbox.get(timeout=0.2)
                except queue.Empty:
                    part = self.next_part()
                    if part:
                        channel.send(part)
                        last = time.monotonic()
                    elif time.monotonic() - last > 1:
                        channel.send(b"P")              # still here
                        last = time.monotonic()
                    elif busy:
                        time.sleep(0.003)               # waiting for the disk
                    continue
                dx = dy = 0
                while isinstance(message, tuple):
                    dx, dy = dx + message[0], dy + message[1]
                    try:
                        message = outbox.get_nowait()
                    except queue.Empty:
                        message = b""
                if dx or dy:
                    channel.send(b"M" + binary.pack(">ii", dx, dy))
                if message:
                    channel.send(message)
        except OSError:
            channel.close()

    # ---- this PC's own mouse and keyboard (called by Desk; True = keep it away)
    def pressed(self, keys):
        if self.state == self.AWAY:
            return any(key in self.held for key in keys)
        return any(self.desk.is_down(key) for key in keys)

    def on_move(self, x, y):
        with self.lock:
            if not self.connected:
                return False
            if self.state == self.AWAY:
                dx, dy = x - self.parked[0], y - self.parked[1]
                late = time.monotonic() - self.since < 0.05 and max(abs(dx), abs(dy)) > 200
                if (dx or dy) and not late:
                    self.outbox.put((dx, dy))
                return True
            if self.state == self.HERE:
                left, top, right, bottom = self.desk.bounds()
                edge = x >= right - 1 if self.side == "right" else x <= left
                if edge and not self.pressed(MOUSE_KEYS):
                    self.go_away((y - top) / max(1, bottom - top))
                    return True
            return False

    def on_wheel(self, amount, sideways):
        with self.lock:
            if self.connected and self.state == self.AWAY:
                self.outbox.put(b"W" + binary.pack(">hB", amount, sideways))
                return True
            return False

    def on_key(self, vk, scan, extended, down):
        with self.lock:
            if not self.connected or scan == 0x21D:     # 0x21D: extra Ctrl of AltGr
                return False
            hotkey = (vk == self.HOTKEY and down and self.pressed(self.CTRL)
                      and self.pressed(self.ALT))
            (self.held.add if down else self.held.discard)(vk)
            if hotkey:
                if vk not in self.swallow:              # not while it repeats
                    self.swallow.add(vk)
                    if self.state == self.AWAY:
                        self.outbox.put(b"Q")
                        self.come_back(0.5)
                    elif self.state == self.HERE:
                        self.go_away(0.5)
                return True
            if vk in self.swallow:
                if not down:
                    self.swallow.discard(vk)
                return True
            if self.state != self.AWAY:
                (self.here_down.add if down else self.here_down.discard)(vk)
                return False
            if not down and vk in self.here_down:       # pressed before crossing
                self.here_down.discard(vk)
                return False
            self.outbox.put(b"K" + binary.pack(">HHBB", vk, scan, bool(extended), bool(down)))
            return True

    def go_away(self, height):
        self.state, self.since = self.AWAY, time.monotonic()
        self.held.clear()
        self.parked = self.desk.park()
        self.outbox.put(b"E" + binary.pack(">f", height))
        self.changed()

    def come_back(self, height):
        self.state = self.HERE
        left, top, right, bottom = self.desk.bounds()
        self.desk.place(right - 4 if self.side == "right" else left + 3,
                        round(top + height * (bottom - top)))
        self.changed()

    # ---- what the other PC sends
    def on_message(self, data):
        kind, rest = data[:1], data[1:]
        if kind in b"CDFNBZX":
            self.receive_copy(kind, rest)
            return
        with self.lock:
            if kind == b"E":
                if self.state == self.AWAY:             # both crossed together
                    if self.config["role"] == "host":
                        return
                    self.come_back(0.5)
                self.state = self.GUEST
                left, top, right, bottom = self.desk.bounds()
                height, = binary.unpack(">f", rest)
                self.pointer = [right - 3 if self.side == "right" else left + 2,
                                round(top + max(0, min(1, height)) * (bottom - top - 1))]
                self.desk.move(*self.pointer)
                self.changed()
            elif kind == b"M" and self.state == self.GUEST:
                self.guest_moves(*binary.unpack(">ii", rest))
            elif kind == b"W" and self.state == self.GUEST:
                self.desk.wheel(*binary.unpack(">hB", rest))
            elif kind == b"K" and self.state == self.GUEST:
                vk, scan, extended, down = binary.unpack(">HHBB", rest)
                if down:
                    self.guest_down[vk] = scan, extended
                else:
                    self.guest_down.pop(vk, None)
                self.desk.key(vk, scan, extended, down)
            elif kind == b"Q":
                self.guest_leaves()
            elif kind == b"L" and self.state == self.AWAY:
                self.come_back(*binary.unpack(">f", rest))
            elif kind == b"S":
                self.set_side("left" if rest == b"L" else "right", tell=False)

    def guest_moves(self, dx, dy):
        left, top, right, bottom = self.desk.bounds()
        x, y = self.pointer[0] + dx, self.pointer[1] + dy
        beyond = x >= right if self.side == "right" else x < left
        if beyond and not any(key in self.guest_down for key in MOUSE_KEYS):
            height = (self.pointer[1] - top) / max(1, bottom - top)
            self.guest_leaves()
            self.outbox.put(b"L" + binary.pack(">f", height))
            return
        x, y = max(left, min(right - 1, x)), max(top, min(bottom - 1, y))
        for place in ((x, y), (x, self.pointer[1]), (self.pointer[0], y)):
            if self.desk.on_screen(*place):             # screens of unequal size
                self.pointer = list(place)
                break
        self.desk.move(*self.pointer)

    def guest_leaves(self):
        """Let go of every key the other PC still holds down here."""
        if self.state == self.GUEST:
            for vk, (scan, extended) in self.guest_down.items():
                self.desk.key(vk, scan, extended, False)
            self.guest_down.clear()
            self.state = self.HERE
            self.changed()


class DemoShare(Share):
    """For --demo: looks connected, but reads and sends nothing."""
    def save(self):
        pass

    def start(self):
        self.quit, self.connected = threading.Event(), True
        self.say("Connected to PC-2")

    def stop(self):
        self.quit, self.connected = None, False
        self.say("Off")


# -------------------------------------------------------------- setup window
class Setup(tk.Toplevel):
    """Pair two PCs: one shows a code, the other one types it."""

    def __init__(self, app):
        super().__init__(app.root)
        self.app, self.share = app, app.share
        c = self.colors = DARK if app.dark else LIGHT
        zoom = self.winfo_fpixels("1i") / 96
        self.px = px = lambda value: round(value * zoom)
        self.withdraw()                         # until it is complete
        self.title(f"{TITLE} - Connect two PCs")
        self.icon = tk.PhotoImage(master=self, data=png(logo_pixels(32), 32, 32))
        self.iconphoto(False, self.icon)
        self.configure(bg=c["back"], padx=px(20), pady=px(16))
        self.resizable(False, False)
        self.code, self.typed = tk.StringVar(), tk.StringVar()
        self.status, self.last = tk.StringVar(), None

        self.words("Run SeamlessMonitor on both PCs, on the same network.", "soft").pack(anchor="w")
        self.words("On the first PC", "text", True).pack(anchor="w", pady=(px(14), px(4)))
        row = tk.Frame(self, bg=c["back"])
        row.pack(fill="x")
        self.entry(row, self.code, readonly=True).pack(side="left", ipady=px(5))
        self.button(row, "Copy", self.copy).pack(side="right", padx=(px(8), 0))
        self.button(row, "New code", self.new_code).pack(side="right", padx=(px(8), 0))
        self.words("On the second PC, type that code", "text", True).pack(
            anchor="w", pady=(px(16), px(4)))
        row = tk.Frame(self, bg=c["back"])
        row.pack(fill="x")
        entry = self.entry(row, self.typed)
        entry.pack(side="left", ipady=px(5))
        entry.bind("<Return>", lambda e: self.connect())
        self.button(row, "Connect", self.connect).pack(side="right", padx=(px(8), 0))
        self.status_label = self.words("", "soft", textvariable=self.status, wraplength=px(430))
        self.status_label.pack(anchor="w", pady=(px(16), 0))
        self.words("If Windows asks about the firewall, allow private networks.\n"
                   "Keep the code private: it lets a PC control this one.",
                   "soft").pack(anchor="w", pady=(px(8), 0))
        self.bind("<Escape>", lambda e: self.destroy())
        self.update_status()
        self.update_idletasks()
        x = (self.winfo_screenwidth() - self.winfo_reqwidth()) // 2
        self.geometry(f"+{x}+{(self.winfo_screenheight() - self.winfo_reqheight()) // 3}")
        self.deiconify()
        self.lift()
        self.focus_force()

    def words(self, text, color, bold=False, **more):
        return tk.Label(self, text=text, fg=self.colors[color], bg=self.colors["back"],
                        justify="left", font=("Segoe UI Semibold" if bold else "Segoe UI",
                                              -self.px(14 if bold else 13)), **more)

    def entry(self, parent, variable, readonly=False):
        c = self.colors
        return tk.Entry(parent, textvariable=variable, width=36, relief="flat",
                        font=("Consolas", -self.px(15)), fg=c["text"], bg=c["tile"],
                        readonlybackground=c["tile"], insertbackground=c["text"],
                        highlightthickness=1, highlightbackground=c["border"],
                        highlightcolor=c["accent"], state="readonly" if readonly else "normal")

    def button(self, parent, text, action):
        c = self.colors
        return tk.Button(parent, text=text, command=action, relief="flat", bd=0, cursor="hand2",
                         font=("Segoe UI", -self.px(13)), fg=c["text"], bg=c["hover"],
                         activebackground=c["active"], activeforeground=c["text"],
                         padx=self.px(12), pady=self.px(4))

    def new_code(self):
        self.app.attempt(self.share.pair_as_host)
        self.update_status()

    def copy(self):
        if self.code.get():
            self.clipboard_clear()
            self.clipboard_append(self.code.get())

    def connect(self):
        try:
            self.share.pair_with(self.typed.get())
        except (ValueError, OSError) as error:
            self.show(str(error), "error")

    def show(self, text, color):
        self.status.set(text)
        self.status_label.configure(fg=self.colors[color])

    def update_status(self):
        share = self.share
        if share.config.get("secret") != self.last:
            self.last = share.config.get("secret")
            self.code.set(share.code())
        if share.on:
            self.show(share.status, "accent" if share.connected else "soft")
        else:
            self.show("Not connected yet.", "soft")


# --------------------------------------------------------------------- panel
class Panel(tk.Toplevel):
    """The small window above the tray. draw() paints it from the state below."""
    WIDTH, PAD = 304, 16

    def __init__(self, app, message=""):
        super().__init__(app.root)
        self.app, self.backend = app, app.backend
        self.colors = DARK if app.dark else LIGHT
        self.zoom = self.winfo_fpixels("1i") / 96       # Windows display scale
        self.pictures = {}
        # --- state
        self.extended = self.backend.is_extended()
        self.knob = 1.0 if self.extended else 0.0       # switch position, 0 to 1
        self.screen_side = self.find_side()
        self.dells, self.loaded = [], False
        self.hover, self.busy, self.done = None, "", False
        self.message, self.failed = message, bool(message)
        self.last_used = time.monotonic()

        self.title(TITLE)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.canvas = tk.Canvas(self, bg=self.colors["back"], highlightthickness=0)
        self.canvas.pack()
        self.rounded = self.round_corners()
        self.draw()
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<space>", lambda e: self.toggle())
        for number, key in enumerate(INPUTS, 1):
            self.bind(str(number), lambda e, k=key: self.choose(0, k))
        self.bind("<FocusOut>", lambda e: self.later(200, self.close_if_unused))
        self.bind("<FocusIn>", lambda e: self.later(600, self.settle))
        self.take_focus()
        self.later(1000, self.close_if_forgotten)
        self.load()

    # ---- drawing
    def px(self, value):
        return round(value * self.zoom)

    def font(self, size, bold=False):
        return ("Segoe UI Semibold" if bold else "Segoe UI", -self.px(size))

    def picture(self, name, w, h, layers):
        """Paint once, then reuse."""
        if name not in self.pictures:
            width, height = self.px(w), self.px(h)
            self.pictures[name] = tk.PhotoImage(
                master=self, data=png(paint(width, height, self.zoom, layers()), width, height))
        return self.pictures[name]

    def put(self, x, y, picture, tag=""):
        self.canvas.create_image(self.px(x), self.px(y), image=picture, anchor="nw", tags=tag)

    def write(self, x, y, text, color, size=13, bold=False, anchor="w", **more):
        return self.canvas.create_text(
            self.px(x), self.px(y), text=text, fill=self.colors[color],
            font=self.font(size, bold), anchor=anchor, **more)

    def draw(self):
        canvas, c, pad, right = self.canvas, self.colors, self.PAD, self.WIDTH - self.PAD
        canvas.delete("all")

        # Title
        if "logo" not in self.pictures:
            size = self.px(18)
            self.pictures["logo"] = tk.PhotoImage(
                master=self, data=png(logo_pixels(size), size, size))
        self.put(pad, 15, self.pictures["logo"])
        self.write(pad + 26, 24, TITLE, "text", 14, True)
        canvas.create_line(0, self.px(48), self.px(self.WIDTH), self.px(48), fill=c["line"])

        # Extended display
        self.write(pad, 70, "Extended display", "text", 14, True)
        self.write(pad, 89, self.busy or ("On" if self.extended else "Off"), "soft", 12)
        self.put(right - 44, 68, self.switch_picture(), "toggle")
        self.clickable("toggle", self.toggle)
        y = 108
        if self.extended and not self.busy.startswith("Turning"):
            self.side_buttons(y, "The second screen is on the", "screen", self.screen_side,
                              self.move_screen)
            y += 36

        # Mouse and keyboard
        share = self.app.share
        canvas.create_line(self.px(pad), self.px(y), self.px(right), self.px(y), fill=c["line"])
        self.write(pad, y + 22, "Mouse and keyboard", "text", 14, True)
        self.write(pad, y + 41, self.share_text(), "soft", 12, width=self.px(210))
        self.put(right - 44, y + 20, self.picture(
            f"switch{float(share.on)}", 44, 24, lambda: self.switch_layers(float(share.on))),
            "share")
        self.clickable("share", self.app.toggle_share)
        y += 60
        if share.on:
            self.side_buttons(y, "The other PC is on the", "pc", share.side,
                              lambda side: self.app.attempt(share.set_side, side))
            y += 34
            self.write(pad, y + 11, share.copy_text or "Copy and paste between PCs",
                       "soft", 12, width=self.px(215))
            position = float(share.clipboard_on)
            self.put(right - 44, y - 1, self.picture(
                f"switch{position}", 44, 24, lambda: self.switch_layers(position)), "clipboard")
            self.clickable("clipboard", lambda: self.app.attempt(share.toggle_clipboard))
            y += 36

        # Monitor input, one row for each Dell P2422H
        canvas.create_line(self.px(pad), self.px(y), self.px(right), self.px(y), fill=c["line"])
        ready = bool(self.dells) and not self.busy
        for row in range(max(1, len(self.dells))):
            name = f"Dell {MODEL} input" + (f" ({row + 1})" if len(self.dells) > 1 else "")
            self.write(pad, y + 20, name, "text", 14, True)
            for col, (key, (text, code)) in enumerate(INPUTS.items()):
                x = pad + col * 93
                active = ready and self.dells[row].input == code
                tag = f"tile{row}{key}"
                look = "active" if active else "hover" if ready and self.hover == tag else "tile"
                ink = "accent" if active else "text" if ready else "disabled"
                self.put(x, y + 36, self.picture(
                    look, 86, 62, lambda: [(box(0, 0, 86, 62, 7), c[look])]), tag)
                self.put(x + 21, y + 44, self.picture(
                    key + ink, 44, 24, lambda: connector(key, c[ink])), tag)
                canvas.create_text(
                    self.px(x + 43), self.px(y + 83), text=text, tags=tag,
                    fill=c["text" if ready else "disabled"], font=self.font(12, active))
                if ready:
                    self.clickable(tag, lambda r=row, k=key: self.choose(r, k))
            y += 106

        # One line of help or a problem
        text = self.message or self.help_text()
        if text:
            item = self.write(pad, y + 2, text, "error" if self.failed else "soft", 12,
                              anchor="nw", width=self.px(right - pad))
            y = canvas.bbox(item)[3] / self.zoom
        height = y + (14 if text else 8)
        canvas.configure(width=self.px(self.WIDTH), height=self.px(height))
        if not self.rounded:
            canvas.create_rectangle(0, 0, self.px(self.WIDTH) - 1, self.px(height) - 1,
                                    outline=c["border"])
        self.place()

    def side_buttons(self, y, text, name, chosen, action):
        """A line of text with the buttons Left and Right."""
        c, right = self.colors, self.WIDTH - self.PAD
        self.write(self.PAD, y + 11, text, "soft", 12)
        for x, side in ((right - 106, "left"), (right - 51, "right")):
            tag = f"{name}-{side}"
            look = "active" if chosen == side else "hover" if self.hover == tag else "tile"
            self.put(x, y - 2, self.picture(
                "side" + look, 51, 26, lambda: [(box(0, 0, 51, 26, 6), c[look])]), tag)
            self.write(x + 25, y + 11, side.title(), "text", 12, chosen == side,
                       anchor="center", tags=tag)
            self.clickable(tag, lambda s=side: action(s))

    def find_side(self):
        try:
            return self.backend.screen_side() if self.extended else ""
        except (OSError, RuntimeError):
            return ""

    def move_screen(self, side):
        if self.busy or self.done or side == self.screen_side:
            return
        self.busy, self.message, self.failed = "Moving the second screen...", "", False
        self.screen_side = side
        self.draw()

        def moved(problem):
            self.busy, self.screen_side = "", self.find_side()
            self.message, self.failed = str(problem), bool(str(problem))
            self.last_used = time.monotonic()
            self.draw()
            self.take_focus()

        self.app.work(lambda: move_screen(self.backend, side), moved, self)

    def switch_picture(self):
        position = round(float(self.knob), 2)
        return self.picture(f"switch{position}", 44, 24, lambda: self.switch_layers(position))

    def switch_layers(self, position):
        track = self.colors["accent" if position >= 0.5 else "off"]
        return [(box(0, 0, 44, 24, 12), track),
                (circle(12 + 20 * position, 12, 8.5), self.colors["knob"])]

    def share_text(self):
        share = self.app.share
        if share.state == share.AWAY:
            return f"In use on {share.other}"
        return share.status

    def help_text(self):
        if self.busy or not self.loaded or self.dells:
            return ""
        if not self.extended:
            return "Turn on the extended display to choose an input."
        return f"No Dell {MODEL} found. Check its cable and power."

    def clickable(self, tag, action):
        def enter(_event):
            self.canvas.configure(cursor="hand2")
            self.set_hover(tag)

        def leave(_event):
            self.canvas.configure(cursor="")
            self.set_hover(None)

        self.canvas.tag_bind(tag, "<Button-1>", lambda e: action())
        self.canvas.tag_bind(tag, "<Enter>", enter)
        self.canvas.tag_bind(tag, "<Leave>", leave)

    def set_hover(self, tag):
        if tag != self.hover:
            self.hover = tag
            self.later(1, self.draw)

    def round_corners(self):
        """Rounded corners and shadow on Windows 11. False if not available."""
        if sys.platform != "win32":
            return False
        self.update_idletasks()
        try:
            return C.WinDLL("dwmapi").DwmSetWindowAttribute(
                C.c_void_p(int(self.wm_frame(), 16)), 33, C.byref(i32(2)), 4) == 0
        except (OSError, AttributeError, ValueError):
            return False

    def place(self):
        """In the corner above the tray (below it if the taskbar is on top)."""
        self.update_idletasks()
        left, top, right, bottom = self.backend.work_area()
        gap, width, height = self.px(12), self.winfo_reqwidth(), self.winfo_reqheight()
        y = top + gap if top > 0 else bottom - height - gap
        self.geometry(f"+{max(left, right - width - gap)}+{max(top, y)}")

    # ---- actions
    def load(self):
        self.app.work(lambda: [m for m in self.backend.monitors() if MODEL in m.name.upper()
                               and not m.shared], self.show_monitors, self)

    def show_monitors(self, dells):
        self.loaded = True
        if isinstance(dells, Exception):
            self.message, self.failed, dells = str(dells), True, []
        self.dells = dells
        self.draw()

    def toggle(self):
        if self.busy or self.done:
            return
        wanted = not self.extended
        self.busy = "Turning on..." if wanted else "Turning off..."
        self.message, self.failed = "", False
        self.slide(1.0 if wanted else 0.0)
        self.app.work(lambda: turn_extended(self.backend, wanted), self.toggled, self)

    def toggled(self, problem):
        self.busy, self.loaded, self.dells = "", False, []
        self.extended = self.backend.is_extended()
        self.screen_side = self.find_side()
        self.message, self.failed = str(problem), bool(str(problem))
        self.last_used = time.monotonic()
        self.slide(1.0 if self.extended else 0.0)
        self.take_focus()
        self.load()

    def slide(self, target):
        """Move the switch knob in a few small steps."""
        step = max(-0.25, min(0.25, target - self.knob))
        self.knob += step
        self.draw()
        if self.knob != target:
            self.later(15, lambda: self.slide(target))

    def choose(self, row, key):
        if self.busy or self.done or row >= len(self.dells):
            return
        monitor, (text, code) = self.dells[row], INPUTS[key]
        self.done = True

        def finished(ok):
            if ok is True:
                monitor.input = code
                self.message, self.failed = f"Switching to {text}...", False
                self.later(1000, self.destroy)
            else:
                self.done = False
                self.message, self.failed = ("The monitor did not accept the command. In the "
                                             "monitor's menu, open Others and turn on DDC/CI."), True
            self.draw()

        self.app.work(lambda: self.backend.switch(monitor.gdi, code), finished, self)

    # ---- closing
    def later(self, milliseconds, action):
        """Like after(), but does nothing if the panel was closed meanwhile."""
        return self.app.root.after(milliseconds, lambda: self.winfo_exists() and action())

    def take_focus(self):
        """Focus can jump while a window opens or the screens change, so a
        click elsewhere only closes the panel once it has settled."""
        self.settled = False
        self.later(50, self.focus_force)
        self.later(600, self.settle)

    def settle(self):
        self.settled = self.settled or self.focus_displayof() is not None

    def close_if_unused(self):
        if (self.settled and not self.busy and not self.failed
                and self.focus_displayof() is None):
            self.app.closed_at = time.monotonic()
            self.destroy()

    def close_if_forgotten(self):
        x, y = self.winfo_pointerxy()
        if self.busy or str(self.winfo_containing(x, y) or "").startswith("."):
            self.last_used = time.monotonic()
        if time.monotonic() - self.last_used > (20 if self.failed else 10):
            self.destroy()
        else:
            self.later(1000, self.close_if_forgotten)


class App:
    """Hidden main window: opens the panel and carries out the menu choices."""

    def __init__(self, backend, with_tray=True, show_panel=True):
        self.backend, self.panel, self.tray = backend, None, None
        self.dark, self.closed_at = uses_dark_mode(), 0.0
        self.events, self.jobs, self.results = queue.Queue(), queue.Queue(), queue.Queue()
        self.root = tk.Tk()
        self.root.withdraw()
        self.setup = self.cover = None
        news = lambda: self.events.put("news")
        self.share = (Share(load_config(), news) if with_tray
                      else DemoShare({"secret": b"demo"}, news))
        self.share.files_ready = lambda count: self.events.put(f"files:{count}")
        threading.Thread(target=self.worker, daemon=True).start()
        if with_tray:
            self.tray = Tray(backend, self.events, self.share)
            self.tray.start()
            self.tray.ready.wait(5)
        if with_tray and self.share.paired and self.share.config.get("on"):
            self.attempt(self.share.start)
        if show_panel:
            self.open_panel()
        self.root.after(50, self.check)

    # Monitor commands are slow, so they run beside the window, one at a time.
    def work(self, job, done, panel=None):
        self.jobs.put((job, done, panel))

    def worker(self):
        while True:
            job, done, panel = self.jobs.get()
            try:
                result = job()
            except (OSError, RuntimeError) as error:
                result = error
            self.results.put((done, panel, result))

    def check(self):
        while not self.results.empty():
            done, panel, result = self.results.get()
            if panel is None or panel.winfo_exists():
                done(result)
        while not self.events.empty():
            event = self.events.get()
            if event == "exit":
                if self.panel_open():
                    self.panel.destroy()
                self.share.stop()
                self.tray.close()
                self.finish(time.monotonic() + 2)
                return
            self.handle(event)
        if not self.tray and not self.panel_open():
            self.root.destroy()                 # demo: end with the panel
            return
        self.root.after(50, self.check)

    def finish(self, deadline):
        """End once the tray icon is gone, without blocking Windows meanwhile."""
        if self.tray.is_alive() and time.monotonic() < deadline:
            self.root.after(20, self.finish, deadline)
        else:
            self.root.destroy()

    def panel_open(self):
        return bool(self.panel and self.panel.winfo_exists())

    def open_panel(self, message=""):
        if self.panel_open():
            self.panel.destroy()
        self.dark = uses_dark_mode()
        self.panel = Panel(self, message)

    def handle(self, event):
        if event == "panel":
            if self.panel_open():
                self.panel.destroy()            # a second click closes it
            elif time.monotonic() - self.closed_at > 0.4:
                self.open_panel()
        elif event == "open":
            self.open_panel()
        elif event == "extended":
            if self.panel_open():
                self.panel.toggle()
            else:
                wanted = not self.backend.is_extended()
                self.work(lambda: turn_extended(self.backend, wanted),
                          lambda problem: str(problem) and self.open_panel(str(problem)))
        elif event == "news":
            self.show_news()
        elif event.startswith("files:"):
            count = int(event[6:])
            self.tray.notify("Files ready to paste", f"{count} item{'s' if count > 1 else ''} "
                             f"from {self.share.other}. Press Ctrl + V in a folder.")
        elif event == "share":
            self.toggle_share()
        elif event == "setup":
            self.open_setup()
        elif event == "startup":
            self.attempt(lambda: set_start_with_windows(not starts_with_windows()))

    def attempt(self, action, *values):
        try:
            action(*values)
        except OSError as error:
            self.open_panel(str(error))

    # ---- mouse and keyboard sharing
    def toggle_share(self):
        if self.share.on:
            self.attempt(self.share.switch_off)
        elif self.share.paired:
            self.attempt(self.share.start)
        else:
            self.open_setup()

    def open_setup(self):
        if self.setup and self.setup.winfo_exists():
            self.setup.destroy()
        if self.panel_open():
            self.panel.destroy()
        self.setup = Setup(self)

    def show_news(self):
        if self.panel_open():
            self.panel.draw()
        if self.setup and self.setup.winfo_exists():
            self.setup.update_status()
        away = self.share.state == self.share.AWAY
        if away and not self.cover:
            # A tiny, almost clear window that hides the waiting pointer.
            self.cover = tk.Toplevel(self.root, cursor="none")
            self.cover.overrideredirect(True)
            self.cover.attributes("-topmost", True, "-alpha", 0.01)
            x, y = self.share.parked
            self.cover.geometry(f"9x9+{x - 4}+{y - 4}")
        elif not away and self.cover:
            self.cover.destroy()
            self.cover = None

    def run(self):
        self.root.mainloop()


def main():
    demo = "--demo" in sys.argv
    if not demo and sys.platform != "win32":
        sys.exit("SeamlessMonitor needs Windows. Use --demo to try the panel.")
    sys.setswitchinterval(0.001)                # keep the pointer smooth
    if demo:
        App(DemoBackend(), with_tray=False).run()
    elif any(Tray.load_user32().FindWindowW(f"{name}Tray", None) for name in OLD_TITLES):
        tk.Tk().withdraw()
        messagebox.showinfo(TITLE, "An earlier version is still running.\n\nRight-click its icon "
                            f"near the clock, choose Exit, and start {TITLE} again.")
    elif not Tray.show_running_copy():
        take_over_startup()
        App(WindowsBackend(), show_panel="--tray" not in sys.argv).run()


if __name__ == "__main__":
    main()

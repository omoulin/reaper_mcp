"""Drop files onto an X11 window with the XDND protocol, without moving the mouse.

Used to load .nki files into Kontakt: Kontakt can't be told by a host to load a file, but it
accepts files dropped on its window, and under Wine (yabridge) that window is an X11 window whose
drops arrive through XDND. This module plays the drag source's side of XDND (version 5) directly
with client messages, so it works without a pointer, also under XWayland.

Linux/X11 only; uses libX11 through ctypes (no extra dependency).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

ClientMessage, SelectionRequest, SelectionNotify = 33, 30, 31
PropModeReplace, NoEventMask, CurrentTime = 0, 0, 0
XA_ATOM = 4


class _ClientMessageData(ctypes.Union):
    _fields_ = [("b", ctypes.c_char * 20), ("s", ctypes.c_short * 10), ("l", ctypes.c_long * 5)]


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
                ("format", ctypes.c_int), ("data", _ClientMessageData)]


class XSelectionRequestEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("owner", ctypes.c_ulong), ("requestor", ctypes.c_ulong),
                ("selection", ctypes.c_ulong), ("target", ctypes.c_ulong), ("property", ctypes.c_ulong),
                ("time", ctypes.c_ulong)]


class XSelectionEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("requestor", ctypes.c_ulong), ("selection", ctypes.c_ulong),
                ("target", ctypes.c_ulong), ("property", ctypes.c_ulong), ("time", ctypes.c_ulong)]


class XEvent(ctypes.Union):
    _fields_ = [("type", ctypes.c_int), ("xclient", XClientMessageEvent),
                ("xselectionrequest", XSelectionRequestEvent), ("xselection", XSelectionEvent),
                ("pad", ctypes.c_long * 24)]


class XDNDError(RuntimeError):
    pass


def _xlib() -> ctypes.CDLL:
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        x = ctypes.CDLL(name)
    except OSError as e:
        raise XDNDError(f"libX11 is not available: {e}") from e
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XDefaultRootWindow.restype = ctypes.c_ulong
    x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x.XInternAtom.restype = ctypes.c_ulong
    x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x.XCreateSimpleWindow.restype = ctypes.c_ulong
    x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                                      ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_ulong]
    x.XSetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    x.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
    x.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    x.XPending.argtypes = [ctypes.c_void_p]
    x.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    x.XFlush.argtypes = [ctypes.c_void_p]
    x.XDestroyWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x.XGetAtomName.restype = ctypes.c_void_p
    x.XGetAtomName.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x.XFree.argtypes = [ctypes.c_void_p]
    return x


def file_uri(path: str | Path) -> str:
    return "file://" + quote(str(Path(path).resolve()))


def drop_files(target: int, paths: list[str | Path], x: int, y: int, timeout: float = 10.0,
               display: str | None = None, probe: bool = False,
               action: str = "XdndActionCopy") -> dict:
    """Drop `paths` on X11 window `target` at root coordinates (x, y). Returns what the target answered.
    Raises XDNDError if the target refuses the drop or does not answer. With probe=True, only asks
    whether the drop would be accepted (then cancels it) and returns {"accepted": bool}."""
    X = _xlib()
    dpy = X.XOpenDisplay(display.encode() if display else None)
    if not dpy:
        raise XDNDError("cannot open the X display (is DISPLAY set?)")
    try:
        def atom(name: str) -> int:
            return X.XInternAtom(dpy, name.encode(), 0)

        a = {n: atom(n) for n in ("XdndEnter", "XdndPosition", "XdndStatus", "XdndDrop", "XdndFinished",
                                  "XdndLeave", "XdndSelection", action, "text/uri-list",
                                  "TARGETS", "text/plain;charset=utf-8", "UTF8_STRING")}
        uri_list = "".join(file_uri(p) + "\r\n" for p in paths).encode()
        root = X.XDefaultRootWindow(dpy)
        src = X.XCreateSimpleWindow(dpy, root, -10, -10, 1, 1, 0, 0, 0)
        X.XSetSelectionOwner(dpy, a["XdndSelection"], src, CurrentTime)

        def send(msg: str, l0: int = 0, l1: int = 0, l2: int = 0, l3: int = 0, l4: int = 0) -> None:
            ev = XEvent()
            ev.xclient.type = ClientMessage
            ev.xclient.window = target
            ev.xclient.message_type = a[msg]
            ev.xclient.format = 32
            for i, v in enumerate((l0, l1, l2, l3, l4)):
                ev.xclient.data.l[i] = v
            X.XSendEvent(dpy, target, 0, NoEventMask, ctypes.byref(ev))
            X.XFlush(dpy)

        requested: list[str] = []

        def atom_name(at: int) -> str:
            ptr = X.XGetAtomName(dpy, at)
            if not ptr:
                return str(at)
            name = ctypes.string_at(ptr).decode(errors="replace")
            X.XFree(ptr)
            return name

        def serve(ev: XEvent) -> None:
            req = ev.xselectionrequest
            requested.append(atom_name(req.target))
            reply = XEvent()
            reply.xselection.type = SelectionNotify
            reply.xselection.requestor = req.requestor
            reply.xselection.selection = req.selection
            reply.xselection.target = req.target
            reply.xselection.time = req.time
            reply.xselection.property = req.property
            if req.target == a["TARGETS"]:
                atoms = (ctypes.c_ulong * 2)(a["text/uri-list"], a["TARGETS"])
                X.XChangeProperty(dpy, req.requestor, req.property, XA_ATOM, 32, PropModeReplace,
                                  ctypes.cast(atoms, ctypes.c_char_p), 2)
            elif req.target in (a["text/uri-list"], a["text/plain;charset=utf-8"], a["UTF8_STRING"]):
                X.XChangeProperty(dpy, req.requestor, req.property, req.target, 8, PropModeReplace,
                                  uri_list, len(uri_list))
            else:
                reply.xselection.property = 0  # refuse other formats
            X.XSendEvent(dpy, req.requestor, 0, NoEventMask, ctypes.byref(reply))
            X.XFlush(dpy)

        def wait_for(msg: str, limit: float) -> XClientMessageEvent | None:
            deadline = time.monotonic() + limit
            while time.monotonic() < deadline:
                while X.XPending(dpy):
                    ev = XEvent()
                    X.XNextEvent(dpy, ctypes.byref(ev))
                    if ev.type == SelectionRequest:
                        serve(ev)
                    elif ev.type == ClientMessage and ev.xclient.message_type == a[msg]:
                        return ev.xclient
                time.sleep(0.01)
            return None

        send("XdndEnter", src, 5 << 24, a["text/uri-list"])
        # Like a real drag, move over the target a few times: under Wine the first position only
        # runs the target's DragEnter, and its answer is always "no"; DragOver then decides.
        status = None
        for dx in (-6, -3, 0, 0):
            send("XdndPosition", src, 0, ((x + dx) << 16) | (y & 0xFFFF), CurrentTime, a[action])
            status = wait_for("XdndStatus", timeout)
            if status is None:
                send("XdndLeave", src)
                X.XDestroyWindow(dpy, src)
                raise XDNDError("the window did not answer the drag (no XdndStatus)")
        accepted = bool(status.data.l[1] & 1)
        if probe or not accepted:
            send("XdndLeave", src)
            X.XDestroyWindow(dpy, src)
            if probe:
                return {"accepted": accepted, "requested": requested}
            raise XDNDError(f"the window refused the drop at that position (data requested: {requested})")
        send("XdndDrop", src, 0, CurrentTime)
        finished = wait_for("XdndFinished", timeout)
        result = {"accepted": True, "finished": finished is not None, "requested": requested}
        if finished is not None:
            result["drop_succeeded"] = bool(finished.data.l[1] & 1)
        X.XDestroyWindow(dpy, src)
        return result
    finally:
        X.XCloseDisplay(dpy)


_GEOMETRY = re.compile(r"(\d+)x(\d+)[+-]-?\d+[+-]-?\d+\s+\+(-?\d+)\+(-?\d+)")
_NAME = re.compile(r'^(0x[0-9a-f]+) "(.*)":')


def _tree(root: str = "-root") -> list[dict]:
    args = ["xwininfo", "-root", "-tree"] if root == "-root" else ["xwininfo", "-id", root, "-tree"]
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise XDNDError(f"xwininfo failed: {e}") from e
    wins = []
    for line in out.splitlines():
        line = line.strip()
        m, g = _NAME.match(line), _GEOMETRY.search(line)
        if m and g:
            w, h, x, y = map(int, g.groups())
            wins.append({"id": int(m.group(1), 16), "name": m.group(2), "x": x, "y": y, "width": w, "height": h})
    return wins


def find_windows(pattern: str) -> list[dict]:
    """Named X11 windows whose name matches the regex `pattern`, with absolute geometry."""
    rx = re.compile(pattern)
    return [w for w in _tree() if rx.search(w["name"])]


def find_descendants(window: int, pattern: str) -> list[dict]:
    rx = re.compile(pattern)
    return [w for w in _tree(hex(window)) if rx.search(w["name"])]

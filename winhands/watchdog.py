"""Started detached by the server (outside its job). Two jobs:
- While that server lives, keep the bubbles and menus of parked browsers off the user's screen. The server does it
  too, but its hook thread waits for Python's lock while a run is busy (10 ms and more, measured): enough for the
  user to see a flash. This process does nothing else and hears a new window in about 0.2 ms.
- When that server exits, put back the windows it left parked off-screen. Parked windows wait off-screen between the
  steps of a task; a killed server (MCP reconnect, closed session) runs no atexit, and they would stay off-screen
  until winhands started again.
Usage: pythonw -m winhands.watchdog <server pid>"""
import ctypes
import ctypes.wintypes as _W
import sys
import time

FROM = "winhandsPopupFrom"  # window property: where a popup was before it was moved (see pack / unpack)


def pack(x, y):
    return 1 << 32 | (x & 0xFFFF) << 16 | (y & 0xFFFF)


def unpack(v):
    """(x, y) saved by pack(), else None."""
    if not v or not v >> 32:
        return None
    x, y = (v >> 16) & 0xFFFF, v & 0xFFFF
    return x - 0x10000 if x & 0x8000 else x, y - 0x10000 if y & 0x8000 else y


def root_owner(u, h):
    """GetAncestor(GA_ROOTOWNER), also while the owner is marked as a child window (inputs._as_child): Windows then
    takes the desktop for the owner of all its popups, and of itself."""
    root = u.GetAncestor(h, 3)
    desktop = getattr(u, "GetDesktopWindow", lambda: 0)()
    if not root or root != desktop or h == desktop:
        return root
    h = u.GetAncestor(h, 2) or h  # GA_ROOT
    while (owner := u.GetWindow(h, 4)) and owner != desktop:  # GW_OWNER
        h = owner
    return h


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", _W.DWORD), ("rcMonitor", _W.RECT), ("rcWork", _W.RECT), ("dwFlags", _W.DWORD)]


class PopupKeeper:
    """Moves each popup of a Chromium window that is parked far off-screen over that window. It keeps no list of
    parked windows: where the owner is says it all, whichever session parked it."""

    def __init__(self, u):
        self.u, self.moves, self.pids = u, {}, set()
        self.on_browser = None  # on_browser(pid): a browser with a parked window showed a popup

    def parked(self, r):
        return -30000 < r.left <= -10000

    def seen(self, h):
        """A window was created, shown or moved. True if it was moved off-screen now."""
        u = self.u
        cls = ctypes.create_unicode_buffer(32)
        if not u.GetClassNameW(h, cls, 32) or not cls.value.startswith("Chrome_WidgetWin_") or u.GetAncestor(h, 2) != h:
            return False
        owner = root_owner(u, h)
        r, o = _W.RECT(), _W.RECT()
        if not owner or owner == h or not u.GetWindowRect(owner, ctypes.byref(o)) or not self.parked(o):
            return False
        pid = _W.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value not in self.pids:  # Chromium puts a bubble back on a monitor when it lays it out: hear its moves
            self.pids.add(pid.value)
            if self.on_browser:
                self.on_browser(pid.value)
        if not u.GetWindowRect(h, ctypes.byref(r)) or r.right <= r.left or r.left <= -10000:
            return False
        now = time.monotonic()
        if len(self.moves) > 40:
            self.moves = {x: v for x, v in self.moves.items() if now - v[0] < 2}
        t0, n = self.moves.get(h, (now, 0))
        t0, n = (t0, n + 1) if now - t0 < 2 else (now, 1)
        self.moves[h] = (t0, n)
        if n > 12:
            return False  # the app insists: do not fight it forever
        ax, ay = 0, 0
        mi = _MonitorInfo(ctypes.sizeof(_MonitorInfo))
        if u.GetMonitorInfoW(u.MonitorFromRect(ctypes.byref(r), 2), ctypes.byref(mi)):
            ax, ay = mi.rcWork.left, mi.rcWork.top
        # same place inside its window as it had on the monitor, so a menu and its submenu do not overlap
        dx = min(max(r.left - ax, 0), max(0, (o.right - o.left) - (r.right - r.left)))
        dy = min(max(r.top - ay, 0), max(0, (o.bottom - o.top) - (r.bottom - r.top)))
        u.SetPropW(h, FROM, pack(r.left, r.top))
        u.SetWindowPos(h, 0, o.left + dx, o.top + dy, 0, 0, 0x0415)  # NOSENDCHANGING|NOSIZE|NOZORDER|NOACTIVATE
        return True


def _user32():
    u = ctypes.WinDLL("user32", use_last_error=True)
    P = ctypes.c_void_p
    for fn, res, args in (
            ("GetClassNameW", ctypes.c_int, (P, _W.LPWSTR, ctypes.c_int)), ("GetAncestor", P, (P, _W.UINT)),
            ("GetWindow", P, (P, _W.UINT)), ("GetDesktopWindow", P, ()),
            ("GetWindowRect", _W.BOOL, (P, P)), ("GetWindowThreadProcessId", _W.DWORD, (P, P)),
            ("MonitorFromRect", P, (P, _W.DWORD)), ("GetMonitorInfoW", _W.BOOL, (P, P)),
            ("SetPropW", _W.BOOL, (P, _W.LPCWSTR, P)),
            ("SetWindowPos", _W.BOOL, (P, P, *[ctypes.c_int] * 4, _W.UINT)),
            ("SetWinEventHook", P, (_W.DWORD, _W.DWORD, P, P, _W.DWORD, _W.DWORD, _W.DWORD)),
            ("MsgWaitForMultipleObjects", _W.DWORD, (_W.DWORD, P, _W.BOOL, _W.DWORD, _W.DWORD)),
            ("PeekMessageW", _W.BOOL, (P, P, _W.UINT, _W.UINT, _W.UINT)), ("DispatchMessageW", ctypes.c_ssize_t, (P,))):
        f = getattr(u, fn)
        f.restype, f.argtypes = res, args
    return u


def keep_popups(handle):
    """Keep popups off the screen until the process behind `handle` exits."""
    u = _user32()
    u.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
    u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # physical pixels, like the server
    keeper = PopupKeeper(u)

    @ctypes.WINFUNCTYPE(None, ctypes.c_void_p, _W.DWORD, ctypes.c_void_p, _W.LONG, _W.LONG, _W.DWORD, _W.DWORD)
    def event(hook, ev, h, id_object, id_child, tid, ms):
        if h and id_object == 0 and id_child == 0 and ev != 0x8001:  # the window itself, not its destruction
            try:
                keeper.seen(h)
            except Exception:
                pass
    proc = ctypes.cast(event, ctypes.c_void_p)
    keeper.on_browser = lambda pid: u.SetWinEventHook(0x800B, 0x800B, None, proc, pid, 0, 0x0002)  # LOCATIONCHANGE
    u.SetWinEventHook(0x8000, 0x8002, None, proc, 0, 0, 0x0002)  # CREATE..SHOW; OUTOFCONTEXT|SKIPOWNPROCESS
    handles, msg = (ctypes.c_void_p * 1)(handle), _W.MSG()
    while u.MsgWaitForMultipleObjects(1, handles, False, 0xFFFFFFFF, 0x04FF) == 1:  # 1: a message; 0: it exited
        while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            u.DispatchMessageW(ctypes.byref(msg))


def main(pid):
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes, k.OpenProcess.restype = (_W.DWORD, _W.BOOL, _W.DWORD), ctypes.c_void_p
    k.WaitForSingleObject.argtypes, k.WaitForSingleObject.restype = (ctypes.c_void_p, ctypes.c_uint32), ctypes.c_uint32
    k.CloseHandle.argtypes, k.CloseHandle.restype = (ctypes.c_void_p,), _W.BOOL
    h = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return  # already gone: the next winhands start recovers its windows
    try:
        keep_popups(h)
    except Exception:
        pass  # the windows below matter more
    k.WaitForSingleObject(h, 0xFFFFFFFF)  # INFINITE
    k.CloseHandle(h)
    from winhands.parking import recover_ghosts  # heavy import only once there is work
    recover_ghosts()


if __name__ == "__main__":
    main(int(sys.argv[1]))

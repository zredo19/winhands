"""Game-grade input via SendInput: scan codes, virtual-desktop absolute and raw relative mouse.

Scan codes make DirectInput/raw-input games (Minecraft, SDL/GLFW) see real keys; relative
moves reach raw-input games 1:1 (camera look) but are DPI/speed-scaled for the cursor, so
position the cursor with move() (absolute) and use move_rel() only for game cameras.
"""
import contextlib, ctypes, os, threading, time
from ctypes import wintypes as W
from types import SimpleNamespace

_u32 = ctypes.WinDLL("user32", use_last_error=True)  # private instance: argtypes never clash
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    _u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # physical px (no-op if already aware)
except Exception:
    pass
for _f, _a, _r in (
    (_u32.WindowFromPoint, (W.POINT,), W.HWND),
    (_u32.ChildWindowFromPointEx, (W.HWND, W.POINT, W.UINT), W.HWND),
    (_u32.ScreenToClient, (W.HWND, ctypes.POINTER(W.POINT)), W.BOOL),
    (_u32.GetWindowRect, (W.HWND, ctypes.POINTER(W.RECT)), W.BOOL),
    (_u32.GetClassNameW, (W.HWND, W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.PostMessageW, (W.HWND, W.UINT, W.WPARAM, W.LPARAM), W.BOOL),
    (_u32.IsWindow, (W.HWND,), W.BOOL),
    (_u32.GetAncestor, (W.HWND, W.UINT), W.HWND),
    (_u32.GetWindowThreadProcessId, (W.HWND, ctypes.POINTER(W.DWORD)), W.DWORD),
    (_u32.AttachThreadInput, (W.DWORD, W.DWORD, W.BOOL), W.BOOL),
    (_u32.GetKeyboardState, (ctypes.POINTER(ctypes.c_ubyte),), W.BOOL),
    (_u32.SetKeyboardState, (ctypes.POINTER(ctypes.c_ubyte),), W.BOOL),
    (_u32.SendMessageTimeoutW, (W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, ctypes.POINTER(ctypes.c_size_t)),
     W.LPARAM),
    (_u32.SendMessageTimeoutA, (W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, ctypes.POINTER(ctypes.c_size_t)),
     W.LPARAM),
    (_u32.GetDlgItem, (W.HWND, ctypes.c_int), W.HWND),
    (_u32.GetForegroundWindow, (), W.HWND),
    (_u32.GetWindowLongW, (W.HWND, ctypes.c_int), W.LONG),
    (_u32.SetWindowLongW, (W.HWND, ctypes.c_int, W.LONG), W.LONG),
    (_u32.IsHungAppWindow, (W.HWND,), W.BOOL),
    (_u32.GetGUIThreadInfo, (W.DWORD, ctypes.c_void_p), W.BOOL),
    (_u32.IsChild, (W.HWND, W.HWND), W.BOOL),
    (_u32.IsWindowVisible, (W.HWND,), W.BOOL),
    (_u32.GetWindowTextW, (W.HWND, W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.GetAsyncKeyState, (ctypes.c_int,), ctypes.c_short),
    (_k32.GetTickCount, (), W.DWORD),
    (_k32.GetCurrentThreadId, (), W.DWORD),
    (_k32.CreateMutexW, (ctypes.c_void_p, W.BOOL, W.LPCWSTR), ctypes.c_void_p),
    (_k32.WaitForSingleObject, (ctypes.c_void_p, W.DWORD), W.DWORD),
    (_k32.ReleaseMutex, (ctypes.c_void_p,), W.BOOL),
    (_k32.CloseHandle, (ctypes.c_void_p,), W.BOOL),
):
    _f.argtypes, _f.restype = _a, _r

_ENUM_CHILD_PROC = ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)
_MOD_RESTORE_VKS = (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD), ("dwFlags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):  # MOUSEINPUT sizes the union: omitting it breaks SendInput (error 87)
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", W.DWORD), ("u", _U)]  # x64: 4 + 4 pad + 32 = 40 bytes


assert ctypes.sizeof(INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
_u32.SendInput.argtypes = (W.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_u32.SendInput.restype = W.UINT

# Set-1 make codes by physical key (US names); 0xE0xx = E0-prefixed (sent with EXTENDEDKEY).
SCAN = {
    "esc": 0x01, "escape": 0x01, "-": 0x0C, "=": 0x0D, "backspace": 0x0E, "back": 0x0E, "tab": 0x0F,
    "[": 0x1A, "]": 0x1B, "enter": 0x1C, "return": 0x1C, "ctrl": 0x1D, "lctrl": 0x1D, ";": 0x27,
    "'": 0x28, "`": 0x29, "shift": 0x2A, "lshift": 0x2A, "\\": 0x2B, ",": 0x33, ".": 0x34, "/": 0x35,
    "rshift": 0x36, "control": 0x1D, "alt": 0x38, "lalt": 0x38, "space": 0x39, "capslock": 0x3A, "numlock": 0x45,
    "scrolllock": 0x46, "f11": 0x57, "f12": 0x58,
    "rctrl": 0xE01D, "ralt": 0xE038, "altgr": 0xE038, "win": 0xE05B, "lwin": 0xE05B, "rwin": 0xE05C,
    "apps": 0xE05D, "up": 0xE048, "down": 0xE050, "left": 0xE04B, "right": 0xE04D, "home": 0xE047,
    "end": 0xE04F, "pgup": 0xE049, "pgdn": 0xE051, "pageup": 0xE049, "pagedown": 0xE051, "ins": 0xE052, "insert": 0xE052,
    "del": 0xE053, "delete": 0xE053,
    **{f"f{i}": 0x3A + i for i in range(1, 11)},
    **dict(zip("1234567890", range(0x02, 0x0C))),
    **dict(zip("qwertyuiop", range(0x10, 0x1A))),
    **dict(zip("asdfghjkl", range(0x1E, 0x27))),
    **dict(zip("zxcvbnm", range(0x2C, 0x33))),
}
BTN = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
VBTN = {"left": (0x0201, 0x0202, 0x0203, 0x0001), "right": (0x0204, 0x0205, 0x0206, 0x0002),
        "middle": (0x0207, 0x0208, 0x0209, 0x0010)}
VK = {
    "esc": 0x1B, "escape": 0x1B, "backspace": 0x08, "back": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1, "ctrl": 0x11, "lctrl": 0xA2, "rctrl": 0xA3,
    "alt": 0x12, "lalt": 0xA4, "ralt": 0xA5, "altgr": 0xA5, "space": 0x20, "pgup": 0x21, "pgdn": 0x22,
    "pageup": 0x21, "pagedown": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "ins": 0x2D, "insert": 0x2D, "del": 0x2E, "delete": 0x2E, "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{c: ord(c.upper()) for c in "1234567890abcdefghijklmnopqrstuvwxyz"},
}
TAP = 0.04          # games poll key state per frame: taps shorter than ~30 ms get lost
check = None        # set by the server: raises on kill switch / user interrupt
deny = None         # set by the server: deny(hwnd) raises when that window is on the denylist
held = set()        # ("key", scan) / ("btn", name) currently pressed by us
last = [0.0]        # monotonic time of our latest real input or focus steal
last_at = [None]    # screen point of our latest mouse input; None after keys (they land in the foreground window)
vpos = [None]       # agent's own virtual cursor position (x, y) on screen
last_v = [0.0]      # monotonic time of our latest virtual input
_pointer_queue = {}  # window -> pointer messages posted to it since its last key (see _flush_posted)
last_v_hwnd = [0]   # top-level HWND of our latest virtual pointer action
virtual = False     # set True by server (WINHANDS_VIRTUAL=1): own virtual cursor + background messages
target_hwnd = None  # set by server: () -> int hwnd of the current target window
target_closed = None  # set by server: () -> True when the target window was closed and no other was chosen since
on_action = None    # set by server: marks that a UI action occurred in the current run
guard = None        # set by the server (shared mode): raises if the user is using the PC right now
on_move = None      # set by the server: (x, y) of each absolute move, drawn as the overlay cursor
on_click = None     # set by the server: button name of each press, played as the overlay click ripple
consent = False     # set by the server per run: the user OK'd taking their mouse/keyboard (run(..., confirm=True))
last_tick = [0]     # GetTickCount() of our latest SendInput: GetLastInputInfo counts it as input too


class ForegroundBlocked(RuntimeError):
    """Real input or a focus change refused: the user is using another window (a game, a video, their work)."""


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", W.UINT), ("dwTime", W.DWORD)]


_u32.GetLastInputInfo.argtypes, _u32.GetLastInputInfo.restype = (ctypes.POINTER(LASTINPUTINFO),), W.BOOL
PAUSE = 1.5          # seconds without the user's keyboard or mouse that count as a pause
PAUSE_LIMIT = 10.0   # how long to wait for one
BLOCK_HINT = ("; nothing was sent. Do it in the background (click/type/key/scroll, vkey/vtext), or ask the user to "
              "let winhands take their mouse/keyboard and then run(..., confirm=True)")


def user_idle():
    """Seconds since the user last touched the keyboard or mouse (GetLastInputInfo: no hook). Our own injected
    input counts there too, so input within 100 ms of our latest SendInput is taken as ours."""
    li = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
    if not _u32.GetLastInputInfo(ctypes.byref(li)):
        return float("inf")
    if last_tick[0] and min((li.dwTime - last_tick[0]) & 0xFFFFFFFF, (last_tick[0] - li.dwTime) & 0xFFFFFFFF) < 100:
        return float("inf")
    return ((_k32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000


class UserInFront(RuntimeError):
    """Not done: the user is in another window of the same browser and would lose keystrokes."""


class _NotNow(Exception):
    """The user touched the keyboard or mouse after the wait and before anything was sent: wait again."""


ready = None  # one-shot look, once this session has its turn in the window and before it sends anything


def _look():
    global ready
    look, ready = ready, None
    if look:
        look()


class RealInput:
    """Seconds since the user's own last key or mouse event. GetLastInputInfo also counts what agents and browsers
    inject, so when it reports something recent, low-level hooks (which mark injected events) tell them apart. They
    are installed only then, and only until the wait ends."""

    def __enter__(self):
        self.last = self.heard = None  # the user's latest event; the latest one of any origin
        self.tid, self.on, self.closed, self._set = 0, False, False, threading.Event()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    def stop(self):
        self.closed = True  # a thread that has not started yet sees it; one that has gets the message
        tid, self.tid = self.tid, 0
        if tid:
            _hooks.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT

    def idle(self):
        s = user_idle()
        now = time.monotonic()
        if self.last is None:
            if s >= PAUSE:
                return s
            self.last = self.heard = now - s  # whose it was is not known: the user's
            threading.Thread(target=self._listen, daemon=True, name="winhands-real-input").start()
            self._set.wait(1)
        if not self.on:
            return s
        if now - s > self.heard + 0.1:  # Windows drops a hook that was slow once: never miss the user
            self.last = max(self.last, now - s)
        return now - self.last

    def event(self, injected):
        self.heard = time.monotonic()
        if not injected:
            self.last = self.heard

    def _listen(self):
        @_HOOKPROC
        def key(code, wp, lp):
            if code == 0:
                self.event(ctypes.cast(lp, ctypes.POINTER(W.DWORD))[2] & 0x12)  # KBDLLHOOKSTRUCT.flags
            return _hooks.CallNextHookEx(None, code, wp, lp)

        @_HOOKPROC
        def mouse(code, wp, lp):
            if code == 0:
                self.event(ctypes.cast(lp, ctypes.POINTER(W.DWORD))[3] & 0x03)  # MSLLHOOKSTRUCT.flags
            return _hooks.CallNextHookEx(None, code, wp, lp)
        msg = W.MSG()
        _hooks.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.tid = _hooks.GetCurrentThreadId()
        if self.closed:
            return
        mod = _hooks.GetModuleHandleW(None)
        hs = [_hooks.SetWindowsHookExW(13, key, mod, 0), _hooks.SetWindowsHookExW(14, mouse, mod, 0)]
        self.on = all(hs)
        self._set.set()
        try:
            while self.on and _hooks.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            for h in hs:
                if h:
                    _hooks.UnhookWindowsHookEx(h)


_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, W.WPARAM, W.LPARAM)


def _hook_calls():
    u, k = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    u.SetWindowsHookExW.argtypes, u.SetWindowsHookExW.restype = (ctypes.c_int, _HOOKPROC, W.HINSTANCE, W.DWORD), W.HHOOK
    u.CallNextHookEx.argtypes = (W.HHOOK, ctypes.c_int, W.WPARAM, W.LPARAM)
    u.CallNextHookEx.restype = ctypes.c_ssize_t
    u.UnhookWindowsHookEx.argtypes = (W.HHOOK,)
    u.PostThreadMessageW.argtypes = (W.DWORD, W.UINT, W.WPARAM, W.LPARAM)
    u.SetPropW.argtypes, u.RemovePropW.argtypes = (W.HWND, W.LPCWSTR, W.HANDLE), (W.HWND, W.LPCWSTR)
    k.GetModuleHandleW.argtypes, k.GetModuleHandleW.restype = (W.LPCWSTR,), W.HMODULE
    return SimpleNamespace(**{n: getattr(u, n) for n in (
        "SetWindowsHookExW", "CallNextHookEx", "UnhookWindowsHookEx", "PostThreadMessageW", "PeekMessageW", "GetMessageW",
        "SetPropW", "RemovePropW")},
        GetModuleHandleW=k.GetModuleHandleW, GetCurrentThreadId=k.GetCurrentThreadId)


_hooks = _hook_calls()


def in_user_pause(what, act, again=None):
    """Run act() in a pause of the user: a browser that loads or switches a page takes the keyboard of its other
    windows for a moment. Looks once more right before the first message is sent (see _look). again(): called after a
    wait, to check that the target is still there."""
    global ready
    with RealInput() as real:
        def look():
            if real.idle() < PAUSE:
                raise _NotNow
            real.stop()  # act() goes on, and it can be long: the user's keys no longer pass through here
        end, waited = time.monotonic() + PAUSE_LIMIT, False
        while True:
            while real.idle() < PAUSE:
                if time.monotonic() >= end:
                    raise UserInFront(
                        f"winhands did not {what}: the user is typing or using the mouse with another window of the same "
                        f"browser in front, and would lose keystrokes. Nothing was done; try again in a few seconds")
                if check:
                    check()
                waited = True
                time.sleep(0.02)
            if waited and again:
                again()
            ready = look
            try:
                return act()
            except _NotNow:
                waited = True
            finally:
                ready = None


def _title_of(h):
    buf = ctypes.create_unicode_buffer(256)
    _u32.GetWindowTextW(h, buf, 256)
    return buf.value


def real_input_block(steal=False):
    """Why real input (SendInput: it lands in the foreground window) or, with steal=True, taking the foreground must
    not happen now; None when it may. Fine while winhands' own target window is in front (a game it plays). Never
    into the window the user has in front (their game, a video, their work) unless the user OK'd it for this run.
    Foreground mode (WINHANDS_VIRTUAL=0) keeps the old behaviour."""
    if not virtual or consent:
        return None
    fg = _foreground()
    th = target_hwnd() if target_hwnd else 0
    if fg and th and not steal and (_u32.GetAncestor(fg, 3) or fg) == (_u32.GetAncestor(th, 3) or th):
        return None
    what = "take the foreground from" if steal else "send real input into"
    return f"winhands will not {what} the user's window {_title_of(fg)!r} (in front)"


def _background_target():
    """None when real input may go ahead; else the target hwnd to send to in the background instead."""
    why = real_input_block()
    if why is None:
        return None
    th = target_hwnd() if target_hwnd else 0
    if not th:
        raise ForegroundBlocked(why + BLOCK_HINT)
    return th


def _mark_action():
    if on_action:
        on_action()


def notify_move(x, y):
    """Move the agent's own virtual cursor (overlay arrow) without touching the user's physical mouse."""
    p = (round(x), round(y))
    vpos[0] = p
    last_v[0] = time.monotonic()
    if on_move:
        on_move(*p)


def notify_click(x=None, y=None, btn="left"):
    """Move the agent's virtual cursor (if x,y given) and play the overlay click ripple."""
    if x is not None and y is not None:
        notify_move(x, y)
    last_v[0] = time.monotonic()
    if on_click:
        on_click(btn)


# ---------- pure helpers ----------

def _norm(p, w):
    """Absolute coordinate normalization aimed at the pixel centre (hits every pixel)."""
    return (p * 65536 + 32768) // w


def interpolate(path, max_step=8):
    """Densify a polyline so no step exceeds max_step px (smooth drags/strokes)."""
    pts = [tuple(map(round, path[0]))]
    for (x0, y0), (x1, y1) in zip(path, path[1:]):
        n = max(1, int(max(abs(x1 - x0), abs(y1 - y0)) // max_step) + 1)
        pts += [(round(x0 + (x1 - x0) * i / n), round(y0 + (y1 - y0) * i / n)) for i in range(1, n + 1)]
    return pts


def scan_of(k):
    """Key name / char / raw scan code -> Set-1 scan code (layout-aware for other chars)."""
    if isinstance(k, int):
        return k
    s = SCAN.get(k.lower())
    if s is not None:
        return s
    if len(k) == 1:
        vk = _u32.VkKeyScanW(ord(k)) & 0xFF
        s = _u32.MapVirtualKeyW(vk, 0) if vk != 0xFF else 0
        if s:
            return s
    raise ValueError(f"unknown key {k!r}")


def combo(spec):
    """'ctrl+shift+s' -> [scan, ...] in press order."""
    return [scan_of(p.strip() or p) for p in spec.split("+")] if isinstance(spec, str) else [scan_of(spec)]


def key_input(scan, up=False):
    flags = 0x0008 | (0x0001 if scan > 0xFF else 0) | (0x0002 if up else 0)  # SCANCODE|EXTENDED|KEYUP
    return INPUT(1, _U(ki=KEYBDINPUT(0, scan & 0xFF, flags, 0, 0)))


def mouse_input(dx=0, dy=0, flags=0, data=0):
    return INPUT(0, _U(mi=MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)))  # extra=0 (SDL3 reads it)


# ---------- raw send ----------

def busy(window=0.5):
    """We drive the real mouse/keyboard right now: something held, or injected very recently."""
    return bool(held) or time.monotonic() - last[0] < window


def touch():
    """Before any real input or focus steal: yield to a busy user (guard), then mark the moment."""
    if guard:
        guard()
    last[0] = time.monotonic()


def send(*inputs):
    """Atomic batch. Input into elevated windows is silently dropped by UIPI (not reported).
    Refused (ForegroundBlocked) when it would land in a window the user has in front: see real_input_block."""
    why = real_input_block()
    if why:
        raise ForegroundBlocked(why + BLOCK_HINT)
    if deny:
        _allow_real(inputs)
    touch()
    _mark_action()
    _raw(*inputs)
    last_tick[0] = _k32.GetTickCount()
    last_at[0] = None if any(i.type == 1 for i in inputs) else _cursor()  # INPUT_KEYBOARD = 1


def _cursor():
    p = W.POINT()
    return (p.x, p.y) if _u32.GetCursorPos(ctypes.byref(p)) else None


def _foreground():
    return _u32.GetForegroundWindow()


def where(target=None, since=0.0):
    """What the agent is acting on, for the overlay border: once this run (started at `since`) sent real or virtual
    input, the point of the latest mouse input or the target/foreground window; before that, the target window."""
    if last[0] >= since:
        return last_at[0] or _foreground()
    if last_v[0] >= since and vpos[0]:
        return vpos[0]
    return target or _foreground()


def _raw(*inputs):
    n = len(inputs)
    if _u32.SendInput(n, (INPUT * n)(*inputs), ctypes.sizeof(INPUT)) != n:
        raise ctypes.WinError(ctypes.get_last_error())


def sleep(secs):
    """Sleep in small chunks so the kill switch / user interrupt can abort."""
    end = time.monotonic() + secs
    while True:
        if check:
            check()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.02))


# ---------- virtual / background mouse & keyboard (mouse propio) ----------

def _class_name(h):
    buf = ctypes.create_unicode_buffer(64)
    _u32.GetClassNameW(h, buf, 64)
    return buf.value


def _resolve_hwnd_at(x=None, y=None, hwnd=None):
    """Find the top-level window to receive background input at screen (x, y). Prefers explicit hwnd,
    then the current target window (even when covered or ghost-minimized!) if (x, y) is inside its rect."""
    h = _find_hwnd_at(x, y, hwnd)
    if h and deny:
        deny(h)
    return h


def _allow_point(x, y):
    """Real input lands in whatever window is at that point: refuse one on the denylist."""
    h = _u32.WindowFromPoint(W.POINT(round(x), round(y))) if deny else 0
    if h:
        deny(h)


def _allow_real(events):
    """The same for what is about to be sent: keys land in the window in front, buttons and the wheel under the cursor.
    Letting go of a key or a button is always allowed."""
    if any(i.type == 1 and not i.u.ki.dwFlags & 0x2 for i in events):  # KEYEVENTF_KEYUP
        h = _foreground()
        if h:
            deny(h)
    if any(i.type == 0 and i.u.mi.dwFlags & (0x0002 | 0x0008 | 0x0020 | 0x0080 | 0x0800) for i in events):  # downs, wheel
        p = _cursor()
        if p:
            _allow_point(*p)


def _find_hwnd_at(x, y, hwnd):
    if hwnd and _u32.IsWindow(hwnd):
        return hwnd
    th = target_hwnd() if target_hwnd else 0
    if th and _u32.IsWindow(th):
        if x is None or y is None:
            return th
        r = W.RECT()
        if _u32.GetWindowRect(th, ctypes.byref(r)) and r.left <= x <= r.right and r.top <= y <= r.bottom:
            return th
    if not th and target_closed and target_closed():
        raise TargetClosed()
    if x is not None and y is not None:
        h = _u32.WindowFromPoint(W.POINT(round(x), round(y)))
        if h:
            return _u32.GetAncestor(h, 2) or h  # GA_ROOT
    return th or _foreground()


fake_active = set()      # Chromium windows told they are active by _page_focus (undone by release_page_focus)
_fake_active_state = {}  # hwnd -> (fg_hwnd, last_input_tick) when WA_ACTIVE was last sent


def _last_input_tick():
    fn = getattr(_u32, "GetLastInputInfo", None)
    if fn is None:
        return None
    try:
        li = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        return li.dwTime if fn(ctypes.byref(li)) else None
    except Exception:
        return None


@contextlib.contextmanager
def _ui_turn(h, timeout=6.0, check_stop=True):
    """One winhands session at a time sends input to a UI thread. All the windows of a browser share one thread, with
    one keyboard focus and one Ctrl/Shift state: two sessions working on two windows of the same browser took the
    focus from each other between two letters (lost characters) or released the other's Ctrl (Ctrl+A lost, so the new
    text was added to the old). Re-entrant. After `timeout` the input goes anyway."""
    hm = None
    got = False
    try:
        tid = _u32.GetWindowThreadProcessId(h, None)
        if tid:
            hm = _k32.CreateMutexW(None, False, f"Local\\winhands-ui-{tid}")
    except Exception:
        hm = None  # best effort: the input still goes
    try:
        end = time.monotonic() + timeout
        while hm and not got:
            got = _k32.WaitForSingleObject(hm, 50) in (0, 0x80)  # WAIT_OBJECT_0 | WAIT_ABANDONED
            if not got:
                if time.monotonic() >= end:
                    break
                if check_stop and check:
                    check()
        yield
    finally:
        if hm:
            if got:
                _k32.ReleaseMutex(hm)
            _k32.CloseHandle(hm)


def _lost_focus(root):
    """True when the keyboard focus of root's UI thread is known to be in another window: its page would drop keys."""
    try:
        g = GUITHREADINFO(ctypes.sizeof(GUITHREADINFO))
        if not _u32.GetGUIThreadInfo(_u32.GetWindowThreadProcessId(root, None), ctypes.byref(g)):
            return False
        return bool(g.hwndFocus) and (_u32.GetAncestor(g.hwndFocus, 2) or g.hwndFocus) != root
    except Exception:
        return False


def _beside_front(root, fg=None):
    """True when the window in front is another window of root's own UI thread: the user's window of that browser."""
    try:
        fg = fg or _u32.GetForegroundWindow()
        if not fg or fg == root:
            return False
        t = _u32.GetWindowThreadProcessId(root, None)
        return bool(t and _u32.GetWindowThreadProcessId(fg, None) == t)
    except Exception:
        return False


MARKED = "winhandsChild"  # window property: pid of the server that has it marked as a child window
on_mark = None            # starts the watchdog, which repairs the window if this server is killed meanwhile


@contextlib.contextmanager
def _as_child(root):
    """Windows never activates a child window. Hearing it is active, or a click, makes a Chromium window come to the
    front, and beside the user's own window of that browser nothing stops it (same thread, same process: disabled or
    hidden it still came, measured). Marked WS_CHILD for the few ms it takes to handle the message, it cannot."""
    try:
        style = _u32.GetWindowLongW(root, -16)  # GWL_STYLE
    except Exception:
        style = 0x40000000  # best effort: the message still goes
    if style & 0x40000000:
        yield
        return
    if on_mark:
        on_mark()
    try:
        _hooks.SetPropW(root, MARKED, os.getpid())
        _u32.SetWindowLongW(root, -16, style | 0x40000000)
        yield
    finally:
        _u32.SetWindowLongW(root, -16, _u32.GetWindowLongW(root, -16) & ~0x40000000)
        _hooks.RemovePropW(root, MARKED)


def _tell_active(root, beside=False):
    """WM_ACTIVATE(WA_ACTIVE) to a Chromium window. beside: the user's own window of that browser is in front and must
    stay there. The page still takes posted clicks and letters: they go to its window, not to the Win32 focus."""
    if beside and not getattr(_u32, "IsHungAppWindow", lambda _: 0)(root):
        with _as_child(root):
            _u32.SendMessageTimeoutW(root, 0x0006, 1, 0, 0x0002, 300, None)
        return
    _u32.SendMessageTimeoutW(root, 0x0006, 1, 0, 0x0002, 300, None)  # WM_ACTIVATE WA_ACTIVE, SMTO_ABORTIFHUNG


def _beside_root(ch):
    """Top window of a Chromium window that works beside the user's window of the same browser, else 0."""
    try:
        root = _u32.GetAncestor(ch, 2) or ch
        return root if _class_name(root).startswith("Chrome_WidgetWin_") and _beside_front(root) else 0
    except Exception:
        return 0  # best effort: the input still goes


def _press(ch, msg, mk, lp):
    """Post a mouse button down. Beside the user's window of the same browser: sent, so the window handles it while it
    cannot take the front. Only the button down: what the button up opens needs its real owner window. A sent message
    overtakes the posted ones, so the window first handles the mouse move and the previous click."""
    root = _beside_root(ch)
    if root and not getattr(_u32, "IsHungAppWindow", lambda _: 0)(root):
        _flush_posted(ch, "the previous click")
        with _as_child(root):
            _u32.SendMessageTimeoutW(ch, msg, mk, lp, 0x0002, 300, None)
        return
    _u32.PostMessageW(ch, msg, mk, lp)
    _posted(ch, 1)


def _page_focus(h, force=False):
    """Chromium (Chrome, Edge, Brave, Electron apps) hands keys to the page only while it believes its window is
    active, and a click on an inactive window makes it try to jump to the front. WM_ACTIVATE(WA_ACTIVE) sent to the
    window itself (the real foreground is untouched) gives the page its keyboard focus back and the click no
    reason to jump up. Re-arms whenever another window on the same UI thread (e.g. user's Chrome) is in front,
    or the foreground window / user input tick changed since the last activation."""
    try:
        root = _u32.GetAncestor(h, 2) or h  # GA_ROOT
        fg = _u32.GetForegroundWindow()
        if not _class_name(root).startswith("Chrome_WidgetWin_") or fg == root:
            return
        tick = _last_input_tick()
        same_tid = _beside_front(root, fg)
        if (not force and root in fake_active and not same_tid and _fake_active_state.get(root) == (fg, tick)
                and not _lost_focus(root)):
            return
        _tell_active(root, beside=same_tid)
        fake_active.add(root)
        _fake_active_state[root] = (fg, tick)
    except Exception:
        pass  # best effort: the input still goes


def _keep_page_focus(h):
    """Between two letters: another window took the focus meanwhile, and the page would drop the rest of the text.
    With the user's own window of that browser in front the Win32 focus is theirs: the page only has to hear again
    that it is active when the window in front has changed."""
    try:
        root = _u32.GetAncestor(h, 2) or h
        fg = _u32.GetForegroundWindow()
        if _beside_front(root, fg) and root in fake_active and (_fake_active_state.get(root) or (0,))[0] == fg:
            return
    except Exception:
        pass
    _page_focus(h)


def release_page_focus(skip=(), sync=False):
    """Work on those windows is over: they hear they are inactive again. When sync=True (under a window
    mutex), delivers WA_INACTIVE synchronously before releasing the lock so it never executes out-of-order
    ahead/behind the next waiting agent's SendMessageTimeoutW(WA_ACTIVE). Windows in `skip` (claimed by
    another live winhands session) are left active."""
    skip_s = set(skip) if skip else ()
    for h in list(fake_active):
        if h not in skip_s and _u32.IsWindow(h) and _u32.GetForegroundWindow() != h:
            if sync:
                _u32.SendMessageTimeoutW(h, 0x0006, 0, 0, 0x0002, 200, None)  # WM_ACTIVATE WA_INACTIVE
            else:
                _u32.PostMessageW(h, 0x0006, 0, 0)  # WM_ACTIVATE WA_INACTIVE
    fake_active.clear()
    _fake_active_state.clear()


def _child_target(hwnd, x=None, y=None):
    """Resolve the HWND inside `hwnd` that handles messages at screen (x, y). Chromium/Electron/WebView2 route
    all web + UI messages through their Chrome_WidgetWin_1 window; Win32 apps route to the deepest child."""
    if not hwnd:
        return hwnd
    cls = _class_name(hwnd)
    if cls.startswith("Chrome_WidgetWin_") or cls in ("MozillaWindowClass", "ApplicationFrameWindow"):
        return hwnd
    found = []

    @_ENUM_CHILD_PROC
    def _cb(ch, _):
        if _class_name(ch).startswith("Chrome_WidgetWin_1") and _u32.IsWindowVisible(ch):
            found.append(ch)
            return False
        return True
    _u32.EnumChildWindows(hwnd, _cb, 0)
    if found:
        return found[0]
    if x is None or y is None:
        return _keyboard_child(hwnd)
    cur = hwnd
    for _ in range(16):
        pt = W.POINT(round(x), round(y))
        _u32.ScreenToClient(cur, ctypes.byref(pt))
        nxt = _u32.ChildWindowFromPointEx(cur, pt, 0x0001 | 0x0002)  # CWP_SKIPINVISIBLE | CWP_SKIPDISABLED
        if not nxt or nxt == cur or _class_name(nxt) in ("Intermediate D3D Window", "Chrome_RenderWidgetHostHWND"):
            break
        cur = nxt
    return cur


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", W.DWORD), ("flags", W.DWORD), ("hwndActive", W.HWND), ("hwndFocus", W.HWND),
                ("hwndCapture", W.HWND), ("hwndMenuOwner", W.HWND), ("hwndMoveSize", W.HWND), ("hwndCaret", W.HWND),
                ("rcCaret", W.RECT)]


EDIT_CLASSES = {"Edit", "RichEdit20W", "RichEdit20A", "RICHEDIT50W", "RichEditD2DPT", "Scintilla"}


def _keyboard_child(hwnd):
    """Where the real keyboard would type inside hwnd: its thread's focus window when that is inside hwnd; else
    (a window that was never activated has none yet) its only visible text box; else hwnd itself."""
    g = GUITHREADINFO(ctypes.sizeof(GUITHREADINFO))
    if _u32.GetGUIThreadInfo(_u32.GetWindowThreadProcessId(hwnd, None), ctypes.byref(g)):
        f = g.hwndFocus
        if f and (f == hwnd or _u32.IsChild(hwnd, f)):
            return f
    edits = []

    @_ENUM_CHILD_PROC
    def _cb(ch, _):
        if _class_name(ch) in EDIT_CLASSES and _u32.IsWindowVisible(ch):
            edits.append(ch)
        return True
    _u32.EnumChildWindows(hwnd, _cb, 0)
    return edits[0] if len(edits) == 1 else hwnd


def _client_lp(hwnd, x, y):
    pt = W.POINT(round(x), round(y))
    _u32.ScreenToClient(hwnd, ctypes.byref(pt))
    return ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)


def vmove(x, y, hwnd=None, mk=0):
    """Move the agent's own virtual cursor to screen (x, y) and post WM_MOUSEMOVE to the window."""
    if check:
        check()
    _mark_action()
    h = _resolve_hwnd_at(x, y, hwnd)
    last_v_hwnd[0] = h or 0
    notify_move(x, y)
    if h:
        _page_focus(h)
        ch = _child_target(h, x, y)
        _u32.PostMessageW(ch, 0x0200, mk, _client_lp(ch, x, y))


def vclick_at(x, y, btn="left", count=1, hold=0.02, hwnd=None, activate=True):
    """Click at screen (x, y) using the agent's own virtual cursor (PostMessageW: zero focus steal,
    never moves the user's physical mouse). activate=False: an open list closes when it hears it is active."""
    if check:
        check()
    _mark_action()
    h = _resolve_hwnd_at(x, y, hwnd)
    last_v_hwnd[0] = h or 0
    notify_move(x, y)
    if not h:
        return
    with _ui_turn(h):
        _look()
        _click_at(h, x, y, btn, count, hold, activate)


def _click_at(h, x, y, btn, count, hold, activate=True):
    if activate:
        _page_focus(h)
    ch = _child_target(h, x, y)
    lp = _client_lp(ch, x, y)
    down_m, up_m, dbl_m, mk = VBTN[btn]
    _u32.PostMessageW(ch, 0x0200, 0, lp)
    _posted(ch, 1)
    for i in range(count):
        notify_click(x, y, btn)
        _press(ch, dbl_m if (i == 1 and count == 2) else down_m, mk, lp)
        if hold:
            sleep(hold)
        if i < count - 1 and _beside_root(ch):
            _u32.SendMessageTimeoutW(ch, up_m, 0, lp, 0x0002, 300, None)  # the next, sent, would overtake a posted one
        else:
            _u32.PostMessageW(ch, up_m, 0, lp)
            _posted(ch, 1)
        if i < count - 1:
            sleep(0.03)


def vwheel(clicks, x=None, y=None, hwnd=None):
    """Scroll vertically at the virtual cursor (or target window centre) via WM_MOUSEWHEEL."""
    if check:
        check()
    _mark_action()
    if x is None or y is None:
        if vpos[0]:
            x, y = vpos[0]
        else:
            h0 = _resolve_hwnd_at(hwnd=hwnd)
            r = W.RECT()
            if h0 and _u32.GetWindowRect(h0, ctypes.byref(r)):
                x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            else:
                x, y = _cursor() or (0, 0)
    h = _resolve_hwnd_at(x, y, hwnd)
    last_v_hwnd[0] = h or 0
    notify_move(x, y)
    if h:
        _page_focus(h)
        ch = _child_target(h, x, y)
        if _class_name(ch).startswith("Chrome_WidgetWin_") and h != _u32.GetForegroundWindow():
            # Chromium drops WM_MOUSEWHEEL when WindowFromPoint misses a covered/off-screen window:
            # scroll the focused page/container with PageUp/PageDown instead of silently dropping it.
            vkey("pgup" if clicks > 0 else "pgdn", times=max(1, (abs(clicks) + 2) // 3), hwnd=h)
            return
        lp = ((round(y) & 0xFFFF) << 16) | (round(x) & 0xFFFF)  # WM_MOUSEWHEEL lParam is screen coords
        left = int(clicks * 120)
        while left:  # the delta is a signed 16-bit number: a larger one would scroll the other way
            part = max(-32760, min(32760, left))
            _u32.PostMessageW(ch, 0x020A, (part & 0xFFFF) << 16, lp)
            left -= part


_OUTSIDE = 0xFFF6FFF6  # client point (-10, -10) as the lParam of a mouse message
OLE_DRAG_CLASS = "CLIPBRDWNDCLASS"  # the window that has the mouse capture during Windows' own (OLE) drag and drop


class DragNotDone(RuntimeError):
    """The app uses Windows' own drag and drop, which follows the real mouse: cancelled, nothing was dropped."""


def _outside(ch, h):
    """lParam for ch of a point beyond the corner of its window. Beside ch itself, a card or a list, is still inside."""
    r = W.RECT()
    if ch == h or not _u32.GetWindowRect(_u32.GetAncestor(ch, 2) or h, ctypes.byref(r)):
        return _OUTSIDE
    return _client_lp(ch, r.left - 10, r.top - 10)


def _drain(ch, n, patience=5.0, longest=60.0):
    """Wait until window ch has taken the `n` messages posted to it (see _flush_posted). False when it takes none for
    `patience` seconds, or not all of them in `longest`: a drawing app may need a moment for each move."""
    ask, end = getattr(_u32, "SendMessageTimeoutA", None), time.monotonic() + longest
    for _ in range(n + 1 if ask else 0):
        if not ask(ch, 0, 0, 0, 0x0002, int(patience * 1000), None):  # WM_NULL, SMTO_ABORTIFHUNG
            return not _u32.IsWindow(ch)  # the drop can close or make again what was dragged
        if time.monotonic() >= end:
            return False
        time.sleep(0.001)
    return True


def _ole_drag(ch):
    """Is Windows' own drag and drop going on in the UI thread of window ch?"""
    try:
        g = GUITHREADINFO(ctypes.sizeof(GUITHREADINFO))
        return bool(_u32.GetGUIThreadInfo(_u32.GetWindowThreadProcessId(ch, None), ctypes.byref(g))
                    and g.hwndCapture and _class_name(g.hwndCapture) == OLE_DRAG_CLASS)
    except Exception:
        return False


@contextlib.contextmanager
def _button_held(ch, btn, check_user=True, status=None):
    """The UI thread of ch sees the button down, as with a real mouse. Windows' own drag and drop looks at it, and not at
    the messages: it dropped at once, wherever the user's cursor was, what a background drag had just picked up."""
    vk = {"left": 0x01, "right": 0x02, "middle": 0x04}.get(btn, 0x01)
    get_async = getattr(_u32, "GetAsyncKeyState", None)
    if check_user and get_async and _beside_front(_root_of(ch)) and (get_async(vk) & 0x8000):
        end_wait = time.monotonic() + 0.5
        for _ in range(30):
            if not (get_async(vk) & 0x8000) or time.monotonic() >= end_wait:
                break
            if check:
                check()
            time.sleep(0.02)
        if get_async(vk) & 0x8000:
            raise UserInFront(f"the user is holding the {btn} mouse button in another window of this app: "
                              "the drag was not started")
    me = other = 0
    release = [True]

    def hold(down):
        kb = (ctypes.c_ubyte * 256)()
        _u32.GetKeyboardState(kb)
        kb[vk] = 0x80 if (down or (get_async and (get_async(vk) & 0x8000))) else 0
        _u32.SetKeyboardState(kb)
    attached = False
    try:
        try:
            me, other = _k32.GetCurrentThreadId(), _u32.GetWindowThreadProcessId(ch, None)
            attached = me != other and bool(_u32.AttachThreadInput(me, other, True))
            if attached:
                hold(True)
        except Exception:
            pass  # best effort: the drag still goes
        if status is not None:
            status[0] = attached
        yield release
    finally:
        if attached:
            try:
                if release[0]:
                    hold(False)
            finally:
                _u32.AttachThreadInput(me, other, False)


def _cancel_ole(ch):
    """Escape, as the user would. -> True when Windows' own drag and drop has ended."""
    end = time.monotonic() + 3
    for _ in range(10):
        if not _ole_drag(ch):
            return True
        _u32.PostMessageW(ch, 0x0100, 0x1B, 0x00010001)
        _u32.PostMessageW(ch, 0x0101, 0x1B, 0xC0010001)
        again = time.monotonic() + 0.5
        for _ in range(120):
            if not _ole_drag(ch) or time.monotonic() >= again:
                break
            time.sleep(0.005)
        if time.monotonic() >= end:
            return not _ole_drag(ch)
    return not _ole_drag(ch)


class _Drag:
    """The end of a background drag. The button is released only when the app has taken the moves and no drag of
    Windows' own is going on: that one would drop on whatever the user's cursor is on."""
    def __init__(self, ch, h, btn, up_m, mk, held):
        self.ch, self.h, self.btn, self.up_m, self.mk, self.held = ch, h, btn, up_m, mk, held
        self.posted, self.end, self.ole, self.watched, self.released = 2, None, False, False, False
        self._lock = threading.Lock()

    def let_go(self, patience=5.0):
        """-> False when the app is too busy: the button is still down."""
        with self._lock:
            return self._let_go_locked(patience)

    def _let_go_locked(self, patience=5.0):
        if self.released:
            return True
        ch, out = self.ch, _outside(self.ch, self.h)
        if not _drain(ch, self.posted, patience):
            return False
        if self.end is None and not _ole_drag(ch):  # stopped. This move can be the one that starts Windows' own drag
            _u32.PostMessageW(ch, 0x0200, self.mk, out)
            if not _drain(ch, 1, patience):
                return False
        if _ole_drag(ch):
            self.ole = True
        if self.ole:
            self.end = None
            if not _cancel_ole(ch):
                return False
        _u32.PostMessageW(ch, self.up_m, 0, out if self.end is None else self.end)
        self.released = True
        _posted(ch, self.posted)
        _drain(ch, 1, patience)  # with the button still held for the app, until it has seen the release
        return True

    def finish(self):
        """-> False when the app is stuck: a thread goes on with it."""
        with self._lock:
            if self.released:
                return True
            already = self.watched
        if not already and self.let_go():
            return True
        self.watch()
        return False

    def watch(self):
        """The app is stuck with the button down: a thread holds it there until the app is back, and then ends the drag
        outside. Whoever asked for the drag does not wait for it."""
        with self._lock:
            if self.watched or self.released:
                return
            self.end, ready, attached_ok = None, threading.Event(), [False]

            def run():
                with _button_held(self.ch, self.btn, check_user=False, status=attached_ok):
                    ready.set()
                    try:
                        end = time.monotonic() + 600
                        for _ in range(3000):
                            if not _u32.IsWindow(self.ch) or time.monotonic() >= end:
                                break
                            with _ui_turn(self.h, timeout=1.0, check_stop=False):
                                if self.let_go(30.0):
                                    break
                            time.sleep(0.2)
                    except Exception:
                        pass
                ready.set()
            t = threading.Thread(target=run, daemon=True, name="winhands-drag")
            self.watched = True
            try:
                t.start()
            except Exception:
                self.watched = False
                raise
        ready.wait(2.0)
        if attached_ok[0]:
            self.held[0] = False  # watcher thread holds the button now; caller leaves it as it is


def vdrag(path, btn="left", duration=0.18, max_step=12, hwnd=None):
    """Drag along `path` using the agent's virtual cursor (WM_LBUTTONDOWN + WM_MOUSEMOVE(MK_LBUTTON) + WM_LBUTTONUP).
    One that is stopped half-way ends outside the window: nothing is dropped, nor is what was held clicked.
    Windows' own drag and drop (files, HTML5) follows the real mouse: it is cancelled and DragNotDone raised."""
    pts = interpolate(path, max_step)
    x0, y0 = pts[0]
    h = _resolve_hwnd_at(x0, y0, hwnd)
    last_v_hwnd[0] = h or 0
    if h:
        _page_focus(h)
    ch = _child_target(h, x0, y0) if h else None
    if not ch:
        vmove(x0, y0, hwnd=h)
        notify_click(x0, y0, btn)
        for px, py in pts[1:]:
            notify_move(px, py)
        return
    with _ui_turn(h):
        if _ole_drag(ch):  # all the windows of a browser share a thread: it can be the user's, in another one
            raise InputNotDelivered("another drag and drop is going on in this app: this one was not started")
        if not _drain(ch, 0, 3.0):  # its messages would be taken late, with the button no longer held
            raise InputNotDelivered("the window is too busy: the drag was not started")
        vmove(x0, y0, hwnd=h)
        notify_click(x0, y0, btn)
        with _button_held(ch, btn) as held:
            _vdrag_held(ch, h, pts, btn, duration, held)


def _vdrag_held(ch, h, pts, btn, duration, held):
    down_m, up_m, _, mk = VBTN[btn]
    drag_, free = _Drag(ch, h, btn, up_m, mk, held), False
    try:
        _posted(ch, 1)  # the move before
        _press(ch, down_m, mk, _client_lp(ch, *pts[0]))
        dt = duration / max(1, len(pts) - 1)
        for px, py in pts[1:]:
            if check:
                check()
            if _ole_drag(ch):
                drag_.ole = True
                break
            last_v_hwnd[0] = h or 0
            notify_move(px, py)
            _u32.PostMessageW(ch, 0x0200, mk, _client_lp(ch, px, py))
            drag_.posted += 1
            if dt:
                sleep(dt)
        else:
            drag_.end = _client_lp(ch, *pts[-1])
    finally:
        try:
            free = drag_.finish()
        except BaseException:  # a stop also arrives by itself, at any point (server._interrupt): do it all again
            free = drag_.finish()
            raise
    if not free:
        raise InputNotDelivered("the app stopped answering during the drag: winhands ends it outside the window, without "
                                "dropping anything, when the app is back. observe() and check before going on")
    if drag_.ole:
        raise DragNotDone("this app uses Windows' own drag and drop, which follows the user's real mouse and not the "
                          "background one: the drag was cancelled and nothing was dropped. Use what the app offers instead "
                          "(cut and paste, upload(), a menu), or ask the user for the mouse: drag(..., real=True) with "
                          "confirm=True")


def _vk_of(k):
    if isinstance(k, int):
        return k, _u32.MapVirtualKeyW(k, 0)
    low = k.lower()
    vk = VK.get(low)
    if vk is not None:
        sc = SCAN.get(low, _u32.MapVirtualKeyW(vk, 0))
        return vk, sc
    if len(k) == 1:
        r = _u32.VkKeyScanW(ord(k))
        if r != -1 and (r & 0xFF) != 0xFF:
            vk = r & 0xFF
            return vk, _u32.MapVirtualKeyW(vk, 0)
    raise ValueError(f"unknown key {k!r}")


def _dialog_default(h):
    """Enter in a Win32 dialog (#32770: Open/Save, message boxes). Dialogs take Enter through IsDialogMessage,
    which ignores posted keys, so post what Enter would send: WM_COMMAND of the default button (DM_GETDEFID),
    IDOK when the dialog names none."""
    res = ctypes.c_size_t(0)
    ok = _u32.SendMessageTimeoutW(h, 0x0400, 0, 0, 0x0002, 200, ctypes.byref(res))  # DM_GETDEFID, SMTO_ABORTIFHUNG
    cid = res.value & 0xFFFF if ok and (res.value >> 16) & 0xFFFF == 0x534B else 1  # DC_HASDEFID, else IDOK
    _u32.PostMessageW(h, 0x0111, cid, _u32.GetDlgItem(h, cid) or 0)  # WM_COMMAND(id, BN_CLICKED), button hwnd


class TargetClosed(RuntimeError):
    """The target window was closed. The action was not sent: it would have landed in the user's window in front."""

    def __init__(self, what="The target window was closed: nothing was sent, because it would have landed in the "
                            "window in front"):
        super().__init__(what + ". observe(target=...) first")


class InputNotDelivered(RuntimeError):
    """The target window was too busy to process a key: nothing else of that action was sent."""


SYNC_WAIT_MS = 8000  # how long a busy Chromium window may take to process one synchronous key message


def _deliver(ch, msg, wp, lp, what):
    """Synchronous key message to a Chromium window that must be processed before anything else is sent.
    Giving up early is what mixed old and new text: the window handled the key after Ctrl was already released
    (Ctrl+A lost) or after later keys. Raises InputNotDelivered when the window does not answer in time."""
    r = _u32.SendMessageTimeoutW(ch, msg, wp, lp, 0x0002, SYNC_WAIT_MS, None)  # SMTO_ABORTIFHUNG
    if r is not None and r == 0 and _u32.IsWindow(ch):  # a window closed by the key itself (ctrl+w) also returns 0
        raise InputNotDelivered(f"the window is too busy: {what} was not processed in {SYNC_WAIT_MS / 1000:g} s and "
                                "may still arrive late; observe() and check the field before going on")


def _posted(ch, n):
    """Remember `n` pointer messages just posted to window `ch` (see _flush_posted)."""
    if _class_name(ch).startswith("Chrome_WidgetWin_"):
        _pointer_queue[ch] = min(60, _pointer_queue.get(ch, 0) + n)


def _flush_posted(ch, what):
    """Let a Chromium window handle the clicks posted to it before keys are sent: Windows hands over sent messages
    ahead of posted ones, so text typed right after a click went to the field that had the focus before it.
    A sent message is only answered when the thread comes back for the next posted one: one per posted message."""
    n = _pointer_queue.pop(ch, 0)
    for _ in range(n + 1 if n else 0):
        _deliver(ch, 0, 0, 0, what)  # WM_NULL
        time.sleep(0.001)


def _char_of(main_k, vk):
    """Character code a plain key types (what TranslateMessage would add to a posted key), 0 when it types none."""
    if vk in (0x0D, 0x08, 0x09, 0x20, 0x1B):
        return vk
    if isinstance(main_k, str) and len(main_k) == 1:
        return ord(main_k.lower())
    return 0


def _plain_edit(cls):
    """Is it a classic Edit, or a WinForms/VCL subclass of it?"""
    return "edit" in cls.lower() and "rich" not in cls.lower()


def _classic_edit(cls):
    """Is it a Win32 Edit control itself (Edit, WindowsForms10.EDIT.*, TEdit, TMemo)? Other editors with 'edit' in
    their class name (such as TSynEdit) ignore EM_REPLACESEL and control characters."""
    low = cls.lower()
    return low in ("edit", "tedit", "tmemo") or low.startswith("windowsforms10.edit.")


def vkey(spec, times=1, hwnd=None, activate=True):
    """Send key or shortcut ('enter', 'ctrl+t', 'ctrl+w', 'pgdn', etc.) directly to the target window
    in the background via PostMessageW (+ AttachThreadInput/SetKeyboardState for modifiers)."""
    if check:
        check()
    _mark_action()
    h = _resolve_hwnd_at(hwnd=hwnd)
    if not h:
        return
    with _ui_turn(h):
        _look()
        _vkey_at(h, spec, times, activate)


def _own_bubble(h):
    """Browser bubble of window h (site information, downloads...) that is the active window of its UI thread, else 0."""
    try:
        root = _u32.GetAncestor(h, 2) or h
        g = GUITHREADINFO(ctypes.sizeof(GUITHREADINFO))
        if not _u32.GetGUIThreadInfo(_u32.GetWindowThreadProcessId(root, None), ctypes.byref(g)):
            return 0
        a = g.hwndActive
        return a if (a and a != root and _u32.IsWindowVisible(a) and _u32.GetAncestor(a, 3) == root
                     and _class_name(a).startswith("Chrome_WidgetWin_")) else 0
    except Exception:
        return 0


def _mod_vks(mods, spec):
    """Virtual keys of a shortcut's modifiers. One that cannot be held is an error: the bare letter would be typed."""
    out = []
    for m in mods:
        ml = m.lower()
        if ml in ("ctrl", "control", "lctrl", "rctrl"):
            out += [0x11, 0xA2]
        elif ml in ("shift", "lshift", "rshift"):
            out += [0x10, 0xA0]
        elif ml in ("alt", "lalt", "ralt", "altgr"):
            out += [0x12, 0xA4]
        else:
            raise ValueError(f"modifier {m!r} in {spec!r} cannot be sent to a window in the background: only ctrl, shift "
                             "and alt; nothing was sent")
    return out


def _vkey_at(h, spec, times, activate=True):
    # Escape closes the open bubble, as it does for the user. Its window never hears a key sent to the browser's one
    bubble = _own_bubble(h) if isinstance(spec, str) and spec.strip().lower() in ("esc", "escape") else 0
    parts = [p.strip() for p in spec.split("+")] if isinstance(spec, str) else [spec]
    mods, main_k = parts[:-1], parts[-1]
    mod_vks = _mod_vks(mods, spec)
    if activate and not bubble:
        _page_focus(h)
    if not mods and isinstance(main_k, str) and main_k.lower() in ("enter", "return") and _class_name(h) == "#32770":
        for _ in range(times):
            _dialog_default(h)
        return
    ch = bubble or _child_target(h, *(vpos[0] if vpos[0] else (None, None)))
    vk, sc = _vk_of(main_k)
    ext = (1 << 24) if sc > 0xFF else 0
    sc_b = (sc & 0xFF) << 16
    lp_down = 1 | sc_b | ext
    lp_up = 1 | sc_b | ext | (1 << 30) | (1 << 31)
    sys_key = any(v == 0x12 for v in mod_vks) and not any(v == 0x11 for v in mod_vks)
    down_msg = 0x0104 if sys_key else 0x0100  # WM_SYSKEYDOWN vs WM_KEYDOWN
    up_msg = 0x0105 if sys_key else 0x0101    # WM_SYSKEYUP vs WM_KEYUP
    if sys_key:
        lp_down |= (1 << 29)
        lp_up |= (1 << 29)
    get_fg = getattr(_u32, "GetForegroundWindow", None)
    get_async = getattr(_u32, "GetAsyncKeyState", None)
    get_anc = getattr(_u32, "GetAncestor", None)
    is_chr = _class_name(ch).startswith("Chrome_WidgetWin_")
    char = 0 if mod_vks else _char_of(main_k, vk)
    if set(mod_vks) == {0x11, 0xA2} and vk in (0x41, 0x43, 0x56, 0x58, 0x5A) and _classic_edit(_class_name(ch)):
        char = vk & 0x1F  # a classic Edit does Ctrl+A/C/V/X/Z at this character, not at the key
    if is_chr:
        _flush_posted(ch, repr(spec))

    def _sync(msg, lp, wp=vk):
        if is_chr:
            _deliver(ch, msg, wp, lp, repr(spec))
        else:  # a Win32/Qt app may run a modal dialog inside the key handler: never wait long nor treat it as an error
            _u32.SendMessageTimeoutW(ch, msg, wp, lp, 0x0002, 500, None)

    for _ in range(times):
        attached = False
        kb_saved = False
        kb_orig = (ctypes.c_ubyte * 256)()
        pre_async = None
        # (other apps get plain keys posted: sent ones skip their message loop, where Tab and accelerators are handled)
        any_mod_down = bool(is_chr and not mod_vks and get_async
                            and any(get_async(mvk) & 0x8000 for mvk in _MOD_RESTORE_VKS))
        need_kb = bool(mod_vks or any_mod_down)
        try:
            if need_kb:
                tid_self = _k32.GetCurrentThreadId()
                tid_target = _u32.GetWindowThreadProcessId(ch, None)
                # Avoid corrupting a shared Chromium UI thread's keyboard state while the user actively
                # types in another foreground window of the same thread (e.g. a second Brave window).
                fg = get_fg() if get_fg else 0
                if fg and fg != h and fg != ch:
                    fg_root = (get_anc(fg, 2) or fg) if get_anc else fg
                    h_root = (get_anc(h, 2) or h) if get_anc else h
                    if fg_root != h_root and _u32.GetWindowThreadProcessId(fg, None) == tid_target:
                        end_wait = time.monotonic() + 0.35
                        while user_idle() < 0.25 and time.monotonic() < end_wait:
                            if check:
                                check()
                            time.sleep(0.02)
                if tid_self != tid_target:
                    attached = bool(_u32.AttachThreadInput(tid_self, tid_target, True))
                kb_mod = (ctypes.c_ubyte * 256)()
                _u32.GetKeyboardState(kb_orig)
                kb_saved = True
                if get_async:
                    pre_async = {mvk: bool(get_async(mvk) & 0x8000) for mvk in _MOD_RESTORE_VKS}
                ctypes.memmove(kb_mod, kb_orig, 256)
                # Clear unrequested modifiers so user-held Shift/Ctrl/Alt in another app (e.g. Velox)
                # never turns enter into Shift+Enter (new Chrome window) or ctrl+a into Ctrl+Shift+A!
                for mvk in _MOD_RESTORE_VKS:
                    kb_mod[mvk] &= 0x7F
                for mvk in mod_vks:
                    kb_mod[mvk] = 0x80
                _u32.SetKeyboardState(kb_mod)
                # Synchronous delivery keeps the modifier state exact while WindowProc handles the key
                # (prevents async PostMessage races where Ctrl+A/V/S leaks as plain 'a'/'v'/'s' in busy apps).
                _sync(down_msg, lp_down)
                if char:
                    _sync(0x0102, lp_down, char)
                _sync(up_msg, lp_up)
            elif is_chr:
                # Every key is sent, like vtext's characters: those overtake posted keys, so an Enter arrived before
                # the arrow pressed just before it. Nothing translates a sent key, so its WM_CHAR goes along.
                _sync(down_msg, lp_down)
                if char:
                    _sync(0x0102, lp_down, char)
                _sync(up_msg, lp_up)
            else:
                # The app's own message loop turns a posted key into its WM_CHAR: posting one too typed Enter,
                # Tab, Space and Backspace twice (a form was submitted twice).
                _u32.PostMessageW(ch, down_msg, vk, lp_down)
                _u32.PostMessageW(ch, up_msg, vk, lp_up)
        finally:
            if kb_saved:
                if get_async and pre_async is not None:
                    for mvk in _MOD_RESTORE_VKS:
                        now_down = bool(get_async(mvk) & 0x8000)
                        if now_down != pre_async[mvk] or bool(kb_orig[mvk] & 0x80) != now_down:
                            kb_orig[mvk] = (kb_orig[mvk] & 0x7F) | (0x80 if now_down else 0)
                _u32.SetKeyboardState(kb_orig)
            if attached:
                _u32.AttachThreadInput(tid_self, tid_target, False)


def vtext(s, hwnd=None):
    """Type unicode text directly into the target window via WM_CHAR without stealing focus.
    On Chromium uses synchronous SendMessageTimeoutW so rapid bursts never drop trailing characters."""
    _mark_action()
    h = _resolve_hwnd_at(hwnd=hwnd)
    if not h:
        return
    with _ui_turn(h):
        _vtext_at(h, s)


def _one_break(s):
    """Text whose line breaks are all \n: the \r of a Windows one would be typed as an Enter of its own."""
    return s.replace("\r\n", "\n").replace("\r", "\n")


def _send_val(ch, msg, wp=0, lp=0):
    res = ctypes.c_size_t(0)
    ok = _u32.SendMessageTimeoutW(ch, msg, wp, lp, 0x0002, SYNC_WAIT_MS, ctypes.byref(res))
    return res.value if ok else None


def plain_edit_at(hwnd, point=None):
    """The classic Edit of window hwnd that takes the keys, or 0. Uses `point` only when the caller just clicked there;
    otherwise asks where the keyboard focus is (not the last virtual cursor position)."""
    h = _resolve_hwnd_at(hwnd=hwnd)
    ch = _child_target(h, *point) if (h and point) else (_child_target(h) if h else 0)
    return ch if ch and _classic_edit(_class_name(ch)) else 0


def edit_insert(ch, s, replace=False):
    """Put text in classic Edit `ch`, in place of what is selected or, with replace, of all it holds. Without the
    clipboard: a Ctrl+V that a busy app takes late pastes what the user had copied."""
    if check:
        check()
    s, style = _one_break(s), _u32.GetWindowLongW(ch, -16)
    if style & 0x0800:  # ES_READONLY: the message below would write in it
        raise InputNotDelivered("the field is read-only: nothing was written")
    if "\x00" in s:
        raise InputNotDelivered("the text contains a NUL character: nothing was written")
    _mark_action()
    ins = s.replace("\n", "\r\n")
    ins_len = len(ins.encode("utf-16-le")) // 2
    buf = ctypes.create_unicode_buffer(ins)
    with _ui_turn(ch):
        limit = _send_val(ch, 0x00D5)  # EM_GETLIMITTEXT
        if limit is None:
            raise InputNotDelivered("the app is too busy: nothing was written")
        if replace:
            expected = ins_len
        else:
            before = _send_val(ch, 0x000E)  # WM_GETTEXTLENGTH
            if before is None:
                raise InputNotDelivered("the app is too busy: nothing was written")
            start, end = W.DWORD(0), W.DWORD(0)
            if not _u32.SendMessageTimeoutW(ch, 0x00B0, ctypes.addressof(start), ctypes.addressof(end),
                                            0x0002, SYNC_WAIT_MS, None):  # EM_GETSEL
                raise InputNotDelivered("the app is too busy: nothing was written")
            sel_len = end.value - start.value if end.value >= start.value else 0
            expected = max(0, before - sel_len) + ins_len
        if ins_len and limit and expected > limit:
            raise InputNotDelivered(f"the text is too long for the field (limit {limit}, would be {expected}): "
                                    "nothing was written")
        if replace and not _u32.SendMessageTimeoutW(ch, 0x00B1, 0, -1, 0x0002, SYNC_WAIT_MS, None):  # EM_SETSEL: all
            raise InputNotDelivered("the app is too busy: nothing was written")
        if not _u32.SendMessageTimeoutW(ch, 0x00C2, 1, ctypes.addressof(buf), 0x0002, SYNC_WAIT_MS, None):  # EM_REPLACESEL
            raise InputNotDelivered(f"the app is too busy: the field did not confirm the text in {SYNC_WAIT_MS / 1000:g} s "
                                    "and may still take it; observe() and check the field before trying again")
        after = _send_val(ch, 0x000E)  # WM_GETTEXTLENGTH
        if after is not None and after < expected:
            raise InputNotDelivered(f"the field kept {after} of {expected} characters: it may have a length limit "
                                    "or reject part of the text; observe() and check the field")


def _vtext_at(h, s):
    s = _one_break(s)
    _page_focus(h)
    ch_hwnd = _child_target(h, *(vpos[0] if vpos[0] else (None, None)))
    is_chr = _class_name(h).startswith("Chrome_") or _class_name(ch_hwnd).startswith("Chrome_")
    plain_edit = _plain_edit(_class_name(ch_hwnd))
    sync = is_chr and getattr(_u32, "SendMessageTimeoutW", None) is not None
    if sync:
        _flush_posted(ch_hwnd, "the click before the text")
    for n, ch in enumerate(s):
        if check:
            check()
        if ch == "\n":
            if plain_edit:  # its WM_CHAR would be queued after the posted characters that follow
                _u32.PostMessageW(ch_hwnd, 0x0102, 0x0D, 1)
            else:
                vkey("enter", hwnd=ch_hwnd)
            continue
        if sync and n:
            _keep_page_focus(h)
        b = ch.encode("utf-16-le")
        for i in range(0, len(b), 2):
            u = int.from_bytes(b[i:i + 2], "little")
            if sync:  # synchronous WM_CHAR: characters never get lost or reordered
                _deliver(ch_hwnd, 0x0102, u, 1, f"character {n + 1} of {len(s)}")
            else:
                _u32.PostMessageW(ch_hwnd, 0x0102, u, 1)  # WM_CHAR


# ---------- keyboard ----------

def key_down(k):
    s = scan_of(k)
    send(key_input(s))
    held.add(("key", s))


def key_up(k):
    s = scan_of(k)
    send(key_input(s, up=True))
    held.discard(("key", s))


def press(spec, times=1, hold=TAP, gap=TAP):
    """press('ctrl+shift+s'), press('space', times=3). Holds each tap `hold` s (games poll).
    When the user has another window in front, goes to the target window in the background instead (vkey)."""
    h = _background_target() if isinstance(spec, str) else None
    if h:
        return vkey(spec, times, hwnd=h)
    scans = combo(spec)
    for i in range(times):
        try:
            for s in scans:
                key_down(s)
            sleep(hold)
        finally:
            for s in reversed(scans):
                key_up(s)
        if i < times - 1:
            sleep(gap)


def hold(k, secs):
    """Hold a key for secs (e.g. walk forward in a game)."""
    key_down(k)
    try:
        sleep(secs)
    finally:
        key_up(k)


def text(s):
    """Type any unicode text (VK_PACKET -> WM_CHAR); newlines become Enter. Batches contiguous chars.
    When the user has another window in front, goes to the target window in the background instead (vtext)."""
    h = _background_target()
    if h:
        return vtext(s, hwnd=h)
    batch = []
    for ch in _one_break(s):
        if check:
            check()
        if ch == "\n":
            if batch:
                send(*batch)
                batch.clear()
            press("enter")
            continue
        b = ch.encode("utf-16-le")  # surrogate pairs -> two units
        units = [int.from_bytes(b[i:i + 2], "little") for i in range(0, len(b), 2)]
        batch.extend(INPUT(1, _U(ki=KEYBDINPUT(0, u, 0x0004 | up, 0, 0)))  # KEYEVENTF_UNICODE
                     for u in units for up in (0, 0x0002))
    if batch:
        send(*batch)


def type_keys(s, gap=0.02):
    """Type through physical scan codes (for games that ignore unicode input).
    When the user has another window in front, goes to the target window in the background instead (vtext)."""
    h = _background_target()
    if h:
        return vtext(s, hwnd=h)
    for ch in _one_break(s):
        if ch == "\n":
            press("enter")
            continue
        r = _u32.VkKeyScanW(ord(ch))
        if r == -1 or (r & 0xFF) == 0xFF:
            raise ValueError(f"char {ch!r} not on the current keyboard layout")
        st, sc = (r >> 8) & 0xFF, _u32.MapVirtualKeyW(r & 0xFF, 0)
        # shift state bits: 1 shift, 2 ctrl, 4 alt; ctrl+alt = AltGr (right Alt)
        mods = ([0xE038] if st & 6 == 6 else [0x1D] * bool(st & 2) + [0x38] * bool(st & 4)) \
            + [0x2A] * bool(st & 1)
        for m in mods:
            key_down(m)
        try:
            press(sc, hold=0.02)
        finally:
            for m in reversed(mods):
                key_up(m)
        sleep(gap)


# ---------- mouse ----------

def _virtual():
    g = _u32.GetSystemMetrics
    return g(76), g(77), g(78), g(79)  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CX.., SM_CY..


def move(x, y, real=False):
    """Move cursor to virtual-desktop pixel (x, y). Uses the agent's own virtual cursor by default
    (real=True forces physical hardware SendInput)."""
    if virtual and not real:
        return vmove(x, y)
    vx, vy, vw, vh = _virtual()
    send(mouse_input(_norm(round(x) - vx, vw), _norm(round(y) - vy, vh), 0x0001 | 0x4000 | 0x8000))
    notify_move(x, y)


def move_rel(dx, dy, steps=1, duration=0.0):
    """Relative move for game cameras (raw input gets exact counts). Split into steps for smooth turns."""
    steps = max(1, steps)
    sx = [round(dx * (i + 1) / steps) - round(dx * i / steps) for i in range(steps)]
    sy = [round(dy * (i + 1) / steps) - round(dy * i / steps) for i in range(steps)]
    for a, b in zip(sx, sy):
        send(mouse_input(a, b, 0x0001))
        if duration:
            sleep(duration / steps)


def mouse_down(btn="left"):
    send(mouse_input(flags=BTN[btn][0]))
    held.add(("btn", btn))
    if on_click:
        on_click(btn)


def mouse_up(btn="left"):
    send(mouse_input(flags=BTN[btn][1]))
    held.discard(("btn", btn))


def click_at(x, y, btn="left", count=1, hold=0.03, real=False, hwnd=None):
    """Click at screen px (count=2 double click). Uses the agent's own virtual cursor by default
    (real=True forces physical hardware SendInput)."""
    if virtual and not real:
        return vclick_at(x, y, btn, count, min(hold, 0.02), hwnd=hwnd)
    _allow_point(x, y)
    move(x, y, real=True)
    for i in range(count):
        mouse_down(btn)
        try:
            sleep(hold)
        finally:
            mouse_up(btn)
        if i < count - 1:
            sleep(0.05)


def wheel(clicks, real=False, x=None, y=None):
    """Vertical wheel at the cursor, or at (x, y): +up/away, -down/toward you. Virtual by default (real=True for
    SendInput)."""
    if virtual and not real:
        if (x is None) != (y is None):
            raise ValueError("wheel(clicks, x, y): give both x and y, or none")
        if x is not None:
            h = _resolve_hwnd_at(x, y)
            if h and h != _u32.GetForegroundWindow() and _class_name(_child_target(h, x, y)).startswith("Chrome_WidgetWin_"):
                raise ValueError("wheel(clicks, x, y): a background browser page takes no wheel at a point; use "
                                 "scroll(id, 'down') on the element there")
        return vwheel(clicks, x, y)
    if x is not None and y is not None:
        move(x, y, real=True)
    send(mouse_input(flags=0x0800, data=120 * clicks))


def _root_of(h):
    if not h:
        return 0
    get_anc = getattr(_u32, "GetAncestor", None)
    return (get_anc(h, 2) or h) if get_anc else h


def drag(path, btn="left", duration=0.3, max_step=8, real=False):
    """Press at path[0], move through every point (densified), release at the end. Uses the agent's
    virtual cursor by default (real=True forces physical SendInput)."""
    if virtual and not real:
        return vdrag(path, btn, min(duration, 0.2), max(max_step, 10))
    pts = interpolate(path, max_step)
    _allow_point(*pts[0])
    _allow_point(*pts[-1])
    under = _u32.WindowFromPoint(W.POINT(*pts[0]))
    front = _root_of(under) if under else _root_of(_foreground())
    move(*pts[0], real=True)
    sleep(0.03)
    mouse_down(btn)
    done = False
    try:
        dt = duration / max(1, len(pts) - 1)
        for p in pts[1:]:
            move(*p, real=True)
            if dt:
                sleep(dt)
        sleep(0.03)
        done = True
    finally:
        try:
            if not done:
                _escape_drag(front)
        except ForegroundBlocked:
            pass  # another window is in front now: that Escape is not for it
        finally:
            mouse_up(btn)


def _escape_drag(front):
    """A real drag is stopped: releasing drops what is held right there, half-way. Escape cancels it first, but only
    while Windows' own drag and drop is going on in the window where it started: on a slider or a selection it could
    close a dialog of the user's, and the user can have gone to another window. Sent raw so Ctrl+Alt+Q's kill guard
    never stalls or aborts cleanup before Escape cancels the drag."""
    fg = _foreground()
    if not fg or _root_of(fg) != _root_of(front) or not _ole_drag(fg):
        return
    for vk, name in ((0xA2, "lctrl"), (0xA3, "rctrl"), (0xA4, "lalt"), (0xA5, "ralt"),
                     (0xA0, "lshift"), (0xA1, "rshift")):
        if _u32.GetAsyncKeyState(vk) & 0x8000:  # Ctrl+Alt+Q stopped it: with them Escape opens the Start menu
            _raw(key_input(scan_of(name), up=True))
            held.discard(("key", scan_of(name)))
    esc = scan_of("esc")
    try:
        _raw(key_input(esc))
    finally:
        _raw(key_input(esc, up=True))
        held.discard(("key", esc))
    time.sleep(0.05)


def release_all():
    """Release everything we hold (on kill/timeout/error)."""
    for kind, v in sorted(held, reverse=True):
        try:
            _raw(mouse_input(flags=BTN[v][1]) if kind == "btn" else key_input(v, up=True))  # no guard
        except Exception:
            pass
    held.clear()


def cursor():
    if virtual and vpos[0] is not None:
        return vpos[0]
    p = W.POINT()
    _u32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y

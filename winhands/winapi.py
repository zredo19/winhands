"""Win32 for the live desktop: the calls with their signatures, and what they say about windows, dialogs and screens."""
import ctypes, ctypes.wintypes, os, pathlib, sys, time

from . import common, inputs, watchdog
_W = ctypes.wintypes
_ENUM_PROC = ctypes.WINFUNCTYPE(ctypes.c_bool, _W.HWND, _W.LPARAM)


class _WP(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                ("ptMin", _W.POINT), ("ptMax", _W.POINT), ("rcNorm", _W.RECT)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", _W.DWORD), ("rcMonitor", _W.RECT), ("rcWork", _W.RECT), ("dwFlags", _W.DWORD)]


# Private WinDLL instances with explicit 64-bit-safe signatures (never clash with ctypes.windll / uiautomation,
# and work cleanly in standalone processes like watchdog.py without importing uiautomation).
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_mu = ctypes.WinDLL("user32", use_last_error=True)
_mk = ctypes.WinDLL("kernel32", use_last_error=True)
_dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
for _f, _a, _r in (
    (_u32.EnumWindows, (_ENUM_PROC, _W.LPARAM), _W.BOOL),
    (_u32.EnumChildWindows, (_W.HWND, _ENUM_PROC, _W.LPARAM), _W.BOOL),
    (_u32.FindWindowExW, (_W.HWND, _W.HWND, _W.LPCWSTR, _W.LPCWSTR), _W.HWND),
    (_u32.GetDlgCtrlID, (_W.HWND,), ctypes.c_int),
    (_u32.IsWindow, (_W.HWND,), _W.BOOL),
    (_u32.IsWindowVisible, (_W.HWND,), _W.BOOL),
    (_u32.IsWindowEnabled, (_W.HWND,), _W.BOOL),
    (_u32.IsIconic, (_W.HWND,), _W.BOOL),
    (_u32.IsZoomed, (_W.HWND,), _W.BOOL),
    (_u32.GetWindowTextW, (_W.HWND, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.GetClassNameW, (_W.HWND, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.GetWindowThreadProcessId, (_W.HWND, ctypes.POINTER(_W.DWORD)), _W.DWORD),
    (_u32.GetWindow, (_W.HWND, _W.UINT), _W.HWND),
    (_u32.GetAncestor, (_W.HWND, _W.UINT), _W.HWND),
    (_u32.GetDesktopWindow, (), _W.HWND),
    (_u32.GetForegroundWindow, (), _W.HWND),
    (_u32.SetForegroundWindow, (_W.HWND,), _W.BOOL),
    (_u32.GetWindowRect, (_W.HWND, ctypes.POINTER(_W.RECT)), _W.BOOL),
    (_u32.GetWindowPlacement, (_W.HWND, ctypes.POINTER(_WP)), _W.BOOL),
    (_u32.SetWindowPlacement, (_W.HWND, ctypes.POINTER(_WP)), _W.BOOL),
    (_u32.SetWindowPos, (_W.HWND, _W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, _W.UINT), _W.BOOL),
    (_u32.ShowWindow, (_W.HWND, ctypes.c_int), _W.BOOL),
    (_u32.GetWindowLongW, (_W.HWND, ctypes.c_int), _W.LONG),
    (_u32.SetWindowLongW, (_W.HWND, ctypes.c_int, _W.LONG), _W.LONG),
    (_u32.SetLayeredWindowAttributes, (_W.HWND, _W.COLORREF, ctypes.c_ubyte, _W.DWORD), _W.BOOL),
    (_u32.GetLayeredWindowAttributes,
     (_W.HWND, ctypes.POINTER(_W.COLORREF), ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(_W.DWORD)), _W.BOOL),
    (_u32.RedrawWindow, (_W.HWND, ctypes.POINTER(_W.RECT), _W.HRGN, _W.UINT), _W.BOOL),
    (_u32.GetWindowRgnBox, (_W.HWND, ctypes.POINTER(_W.RECT)), ctypes.c_int),
    (_u32.MonitorFromWindow, (_W.HWND, _W.DWORD), _W.HMONITOR),
    (_u32.MonitorFromRect, (ctypes.POINTER(_W.RECT), _W.DWORD), _W.HMONITOR),
    (_u32.GetMonitorInfoW, (_W.HMONITOR, ctypes.POINTER(_MONITORINFO)), _W.BOOL),
    (_u32.GetSystemMetrics, (ctypes.c_int,), ctypes.c_int),
    (_u32.GetCursorPos, (ctypes.POINTER(_W.POINT),), _W.BOOL),
    (_u32.WindowFromPoint, (_W.POINT,), _W.HWND),
    (_u32.ScreenToClient, (_W.HWND, ctypes.POINTER(_W.POINT)), _W.BOOL),
    (_u32.GetAsyncKeyState, (ctypes.c_int,), ctypes.c_short),
    (_u32.PostMessageW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), _W.BOOL),
    (_u32.SendMessageTimeoutW,
     (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM, _W.UINT, _W.UINT, ctypes.POINTER(ctypes.c_size_t)), _W.LPARAM),
    (_u32.GetDlgItem, (_W.HWND, ctypes.c_int), _W.HWND),
    (_u32.AttachThreadInput, (_W.DWORD, _W.DWORD, _W.BOOL), _W.BOOL),
    (_u32.RegisterHotKey, (_W.HWND, ctypes.c_int, _W.UINT, _W.UINT), _W.BOOL),
    (_u32.UnregisterHotKey, (_W.HWND, ctypes.c_int), _W.BOOL),
    (_u32.PeekMessageW, (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT, _W.UINT), _W.BOOL),
    (_u32.GetMessageW, (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT), ctypes.c_int),
    (_u32.TranslateMessage, (ctypes.POINTER(_W.MSG),), _W.BOOL),
    (_u32.DispatchMessageW, (ctypes.POINTER(_W.MSG),), _W.LPARAM),
    (_u32.MsgWaitForMultipleObjects, (_W.DWORD, ctypes.c_void_p, _W.BOOL, _W.DWORD, _W.DWORD), _W.DWORD),
    (_mu.GetMenu, (_W.HWND,), _W.HMENU), (_mu.GetSubMenu, (_W.HMENU, ctypes.c_int), _W.HMENU),
    (_mu.GetMenuItemCount, (_W.HMENU,), ctypes.c_int),
    (_mu.GetMenuItemID, (_W.HMENU, ctypes.c_int), _W.UINT),
    (_mu.GetMenuStringW, (_W.HMENU, _W.UINT, _W.LPWSTR, ctypes.c_int, _W.UINT), ctypes.c_int),
    (_mu.PostMessageW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), _W.BOOL),
    (_mu.SetWindowPos, (_W.HWND, _W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, _W.UINT), _W.BOOL),
    (_mu.OpenClipboard, (_W.HWND,), _W.BOOL), (_mu.CloseClipboard, (), _W.BOOL),
    (_mu.EmptyClipboard, (), _W.BOOL), (_mu.IsClipboardFormatAvailable, (_W.UINT,), _W.BOOL),
    (_mu.GetClipboardData, (_W.UINT,), ctypes.c_void_p),
    (_mu.SetClipboardData, (_W.UINT, ctypes.c_void_p), ctypes.c_void_p),
    (_mu.EnumClipboardFormats, (_W.UINT,), _W.UINT),
    (_mu.GetClipboardFormatNameW, (_W.UINT, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_mu.GetClipboardOwner, (), _W.HWND), (_mu.CountClipboardFormats, (), ctypes.c_int),
    (_mu.GetOpenClipboardWindow, (), _W.HWND),
    (_mu.RegisterClipboardFormatW, (_W.LPCWSTR,), _W.UINT),
    (_mu.DefWindowProcW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), ctypes.c_ssize_t),
    (_mu.UnregisterClassW, (_W.LPCWSTR, _W.HINSTANCE), _W.BOOL),
    (_mu.GetClassNameW, (_W.HWND, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_mu.NotifyWinEvent, (_W.DWORD, _W.HWND, ctypes.c_long, ctypes.c_long), None),
    (_mu.SetTimer, (_W.HWND, ctypes.c_size_t, _W.UINT, ctypes.c_void_p), ctypes.c_size_t),
    (_mu.KillTimer, (_W.HWND, ctypes.c_size_t), _W.BOOL),
    (_mu.GetMessageW, (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT), ctypes.c_int),
    (_mu.TranslateMessage, (ctypes.POINTER(_W.MSG),), _W.BOOL),
    (_mu.DispatchMessageW, (ctypes.POINTER(_W.MSG),), _W.LPARAM),
    (_mu.PostQuitMessage, (ctypes.c_int,), None),
    (_mk.GetModuleHandleW, (_W.LPCWSTR,), _W.HMODULE),
    (_mk.OpenProcess, (_W.DWORD, _W.BOOL, _W.DWORD), ctypes.c_void_p),
    (_mk.QueryFullProcessImageNameW, (ctypes.c_void_p, _W.DWORD, _W.LPWSTR, ctypes.POINTER(_W.DWORD)), _W.BOOL),
    (_mk.GetExitCodeProcess, (ctypes.c_void_p, ctypes.POINTER(_W.DWORD)), _W.BOOL),
    (_mk.GetCurrentThreadId, (), _W.DWORD),
    (_mk.GlobalAlloc, (_W.UINT, ctypes.c_size_t), ctypes.c_void_p),
    (_mk.GlobalSize, (ctypes.c_void_p,), ctypes.c_size_t),
    (_mk.GlobalLock, (ctypes.c_void_p,), ctypes.c_void_p),
    (_mk.GlobalUnlock, (ctypes.c_void_p,), _W.BOOL),
    (_mk.GlobalFree, (ctypes.c_void_p,), ctypes.c_void_p),
    (_mk.CreateMutexW, (ctypes.c_void_p, _W.BOOL, _W.LPCWSTR), ctypes.c_void_p),
    (_mk.WaitForSingleObject, (ctypes.c_void_p, _W.DWORD), _W.DWORD),
    (_mk.ReleaseMutex, (ctypes.c_void_p,), _W.BOOL),
    (_mk.CloseHandle, (ctypes.c_void_p,), _W.BOOL),
    (_dwm.DwmGetWindowAttribute, (_W.HWND, _W.DWORD, ctypes.c_void_p, _W.DWORD), ctypes.c_long),
    (_dwm.DwmSetWindowAttribute, (_W.HWND, _W.DWORD, ctypes.c_void_p, _W.DWORD), ctypes.c_long),
):
    _f.argtypes, _f.restype = _a, _r

_EXE_CACHE = {}       # pid -> (exe_name, monotonic_expiry)
_EXE_CACHE_TTL = 60.0


def _top_hwnds():
    """Visible top-level hwnds (Win32 EnumWindows, front to back)."""
    out = []

    @_ENUM_PROC
    def cb(h, _):
        if _u32.IsWindowVisible(h):
            out.append(h)
        return True
    _u32.EnumWindows(cb, 0)
    return out


def _title(h):
    buf = ctypes.create_unicode_buffer(512)
    _u32.GetWindowTextW(h, buf, 512)
    return buf.value


def _class_name(h):
    buf = ctypes.create_unicode_buffer(64)
    _u32.GetClassNameW(h, buf, 64)
    return buf.value


def _pid(h):
    pid = _W.DWORD()
    _u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


def _enum_titles(t):
    """Visible top-level hwnds whose title contains t."""
    return [h for h in _top_hwnds() if t in _title(h).lower()]


def _modal(h):
    """Owned dialog: file picker, message box, or any window that blocks its owner. UIA nests these
    under their owner instead of listing them at the root, so they are found through Win32."""
    owner = _u32.GetWindow(h, 4)  # GW_OWNER
    if not owner:
        return False
    return _class_name(h) == "#32770" or not _u32.IsWindowEnabled(owner)


def _is_file_dialog(h):
    """Windows' own Open / Save dialog."""
    return _class_name(h) == "#32770" and bool(_u32.FindWindowExW(h, None, "DUIViewWndClassName", None))


def _dialog_state(h):
    """What a press may change in a dialog: open, blocked by a message of its own, and the texts it shows."""
    if not _u32.IsWindow(h) or not _u32.IsWindowVisible(h):
        return "closed"
    texts = []

    @_ENUM_PROC
    def each(c, _):
        buf = ctypes.create_unicode_buffer(300)
        inputs._u32.SendMessageTimeoutW(c, 0x000D, 300, ctypes.addressof(buf), 0x0002, 100, None)  # WM_GETTEXT
        texts.append((c, buf.value))
        return True
    _u32.EnumChildWindows(h, each, 0)
    return bool(_u32.IsWindowEnabled(h)), tuple(texts)


def _press_dialog_button(h, button, press, name, stop=lambda: None, wait=1.2):
    """Press a button of a file dialog. In a background dialog the accept button's click is sometimes lost: when
    nothing at all changed and the dialog is idle, send it once more the way Enter does; then raise."""
    if not button or _u32.GetDlgCtrlID(button) != 1:  # IDOK: Guardar / Abrir
        return press()
    was = _dialog_state(h)

    def reacted():
        end = time.monotonic() + wait
        while time.monotonic() < end:
            stop()
            if _dialog_state(h) != was:
                return True
            time.sleep(0.05)
        # still working on the click (a slow folder): not idle, so do not press again
        return not inputs._u32.SendMessageTimeoutW(h, 0, 0, 0, 0x0002, 3000, None) or _dialog_state(h) != was

    press()
    if reacted():
        return None
    inputs._u32.PostMessageW(h, 0x0111, 1, button)  # WM_COMMAND(IDOK)
    if not reacted():
        raise common.DialogIgnored(f"the file dialog is still open and unchanged after pressing {name!r} twice: check the file "
                            "name and folder with observe()")


def _dialog_of(h):
    """Frontmost dialog owned by h, if any."""
    return next((x for x in _top_hwnds() if x != h and _u32.GetWindow(x, 4) == h and _modal(x)), None)


def _exe(pid):
    if not pid:
        return "?"
    now = time.monotonic()
    cached = _EXE_CACHE.get(pid)
    if cached and now < cached[1]:
        return cached[0]
    h = _mk.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        _EXE_CACHE.pop(pid, None)
        return "?"
    try:
        buf, n = ctypes.create_unicode_buffer(1024), _W.DWORD(1024)
        ok = _mk.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        name = os.path.basename(buf.value) if ok else "?"
        if name != "?":
            if len(_EXE_CACHE) > 256:
                for k in [k for k, (_, exp) in _EXE_CACHE.items() if now >= exp]:
                    _EXE_CACHE.pop(k, None)
            _EXE_CACHE[pid] = (name, now + _EXE_CACHE_TTL)
        return name
    finally:
        _mk.CloseHandle(h)


def _slot_behind(h, after, x=0, y=0, w=0, hp=0, flags=0x0013):
    """Slot `h` behind `after` without ever promoting a non-topmost window into WS_EX_TOPMOST.
    In Win32, SetWindowPos(h, after, ...) silently sets WS_EX_TOPMOST on `h` whenever `after` is topmost,
    which traps normal windows behind it and breaks taskbar switching."""
    if not h or not getattr(_u32, "IsWindow", lambda _: 1)(h):
        return
    h_top = bool(getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -20) & 0x0008)
    a_top = (bool(after) and after not in (0, 1, -1, -2)
             and bool(getattr(_u32, "GetWindowLongW", lambda *a: 0)(after, -20) & 0x0008))
    if a_top and not h_top:
        after = -2  # HWND_NOTOPMOST: stays behind topmost `after` without inheriting WS_EX_TOPMOST
    getattr(_u32, "SetWindowPos", lambda *a: 0)(h, after, x, y, w, hp, flags)


_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, _W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM)


class _WNDCLASS(ctypes.Structure):
    _fields_ = [("style", _W.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", _W.HINSTANCE), ("hIcon", _W.HICON),
                ("hCursor", _W.HANDLE), ("hbrBackground", _W.HBRUSH), ("lpszMenuName", _W.LPCWSTR),
                ("lpszClassName", _W.LPCWSTR)]


_mu.RegisterClassW.argtypes, _mu.RegisterClassW.restype = (ctypes.POINTER(_WNDCLASS),), _W.ATOM
_mu.PeekMessageW.argtypes = (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT, _W.UINT)
_mu.PeekMessageW.restype = _W.BOOL


# ---------- dialogs of parked windows: keep them off the user's screen ----------

_WINEVENTPROC = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_long,
                                   ctypes.c_long, ctypes.c_uint, ctypes.c_uint)
_mu.SetWinEventHook.argtypes = (_W.UINT, _W.UINT, _W.HMODULE, _WINEVENTPROC, _W.DWORD, _W.DWORD, _W.UINT)
_mu.SetWinEventHook.restype = ctypes.c_void_p
_mu.UnhookWinEvent.argtypes, _mu.UnhookWinEvent.restype = (ctypes.c_void_p,), _W.BOOL
_mu.PostThreadMessageW.argtypes = (_W.DWORD, _W.UINT, _W.WPARAM, _W.LPARAM)
_mu.CreateWindowExW.argtypes = (_W.DWORD, _W.LPCWSTR, _W.LPCWSTR, _W.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, _W.HWND, _W.HMENU, _W.HINSTANCE, _W.LPVOID)
_mu.CreateWindowExW.restype = _W.HWND
_mu.RegisterShellHookWindow.argtypes = _mu.DeregisterShellHookWindow.argtypes = _mu.DestroyWindow.argtypes = (_W.HWND,)
_mu.RegisterWindowMessageW.argtypes, _mu.RegisterWindowMessageW.restype = (_W.LPCWSTR,), _W.UINT


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [("cbSize", _W.UINT), ("hwnd", _W.HWND), ("dwFlags", _W.DWORD), ("uCount", _W.UINT),
                ("dwTimeout", _W.DWORD)]


_mu.FlashWindowEx.argtypes = (ctypes.POINTER(_FLASHWINFO),)


def _mu_class_name(h):
    buf = ctypes.create_unicode_buffer(64)
    return buf.value if _mu.GetClassNameW(h, buf, 64) else ""


def _root_owner(h):
    """The window at the top of the chain of owners of `h` (itself when it has none)."""
    return watchdog.root_owner(_u32, h) if hasattr(_u32, "GetAncestor") else 0


def _popup_owner(h):
    """Main window of one of Chromium's own popups (bubble such as "Restore pages?", menu, tooltip), else 0."""
    try:
        if not _class_name(h).startswith("Chrome_WidgetWin_") or _u32.GetAncestor(h, 2) != h:
            return 0  # GA_ROOT: an embedded browser view is a child window, not a popup
        root = _root_owner(h)
        return root if root and root != h else 0
    except Exception:
        return 0


def _owned(owner):
    """Top-level windows owned (directly or not) by `owner`."""
    out = []

    @_ENUM_PROC
    def cb(h, _):
        if h != owner and _root_owner(h) == owner:
            out.append(h)
        return True
    _u32.EnumWindows(cb, 0)
    return out


def _list_window(owner, box):
    """(hwnd, rect) of the window where Chromium shows the open <select> whose rect is `box`, else (0, None). It hangs
    from the box, left sides aligned: a bubble of the browser over the page is not taken for it."""
    r = ctypes.wintypes.RECT()
    for p in _owned(owner):
        if (_u32.IsWindowVisible(p) and _popup_owner(p) and _u32.GetWindowRect(p, ctypes.byref(r))
                and abs(r.left - box[0]) <= 12 and (abs(r.top - box[3]) <= 12 or abs(r.bottom - box[1]) <= 12)):
            return p, (r.left, r.top, r.right, r.bottom)
    return 0, None


def _moved_popups(owner):
    """{popup: (x, y)} of `owner`'s popups that a watchdog moved off-screen, and where they were. Forgets them."""
    out = {}
    try:
        for h in _owned(owner):
            at = watchdog.unpack(_mu.GetPropW(h, watchdog.FROM))
            if at:
                _mu.RemovePropW(h, watchdog.FROM)
                out[h] = at
    except Exception:
        pass
    return out


def _fade(h):
    """Make a window of another app fully transparent (WS_EX_LAYERED, alpha 0); False if it is layered already."""
    ex = _u32.GetWindowLongW(h, -20)  # GWL_EXSTYLE
    if ex & 0x80000:
        return False
    _u32.SetWindowLongW(h, -20, ex | 0x80000)
    _u32.SetLayeredWindowAttributes(h, 0, 0, 2)  # LWA_ALPHA, 0
    return True


def _unfade_window(h):
    if _u32.IsWindow(h):
        _u32.SetWindowLongW(h, -20, _u32.GetWindowLongW(h, -20) & ~0x80000)
        _u32.RedrawWindow(h, None, None, 0x0485)  # INVALIDATE|ERASE|FRAME|ALLCHILDREN


def _restore_alpha(h):
    """A window left fully transparent (by a winhands that died between creating and parking it) shows again."""
    alpha, flags = ctypes.c_ubyte(), ctypes.wintypes.DWORD()
    if _u32.GetWindowLongW(h, -20) & 0x80000 and _u32.GetLayeredWindowAttributes(
            h, None, ctypes.byref(alpha), ctypes.byref(flags)) and flags.value & 2 and alpha.value == 0:
        _unfade_window(h)


def _virtual_bounds():
    """Virtual desktop bounding box -> (left, top, right, bottom)."""
    g = getattr(_u32, "GetSystemMetrics", None)
    if not g:
        return 0, 0, 1920, 1080
    try:
        vx, vy, vw, vh = int(g(76)), int(g(77)), int(g(78)), int(g(79))
        if vw > 0 and vh > 0:
            return vx, vy, vx + vw, vy + vh
    except Exception:
        pass
    return 0, 0, 1920, 1080


def _virtual_edge():
    """Rightmost 1px column of the virtual desktop -> (x, y, monitor_height). Placing a Chromium ghost window
    here at HWND_BOTTOM keeps 99.95% off-screen while intersecting the monitor by 1px so
    NativeWindowOcclusionTrackerWin never freezes Blink compositing or UIA tree updates."""
    _, vy, vx1, vy1 = _virtual_bounds()
    return vx1 - 1, vy, vy1 - vy


def _frame_rect(h, r):
    """DWM visible frame bounds (excludes invisible 8px resize shadows on Win10/11); falls back to GetWindowRect."""
    try:
        fn = getattr(_dwm, "DwmGetWindowAttribute", None)
        if fn and fn(h, 9, ctypes.byref(r), ctypes.sizeof(r)) == 0 and r.right > r.left and r.bottom > r.top:
            return True
    except Exception:
        pass
    return bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r)))


_DESKTOP_CLASSES = {"Progman", "WorkerW"}  # the desktop always sits at the bottom of the Z-order


def _adjust_to_fit(rect, area):
    """gfx::Rect::AdjustToFit: shrink/shift rect (l, t, r, b) so it fits inside area (l, t, r, b)."""
    def axis(o, s, ao, asz):
        s = min(asz, s)
        return (ao if o < ao else min(ao + asz, o + s) - s), s
    x, w = axis(rect[0], rect[2] - rect[0], area[0], area[2] - area[0])
    y, h = axis(rect[1], rect[3] - rect[1], area[1], area[3] - area[1])
    return x, y, x + w, y + h


def _zoomed_rect(rc):
    """Rect of a maximized window whose normal rect is `rc`: the work area of its monitor and the frame around it."""
    l, t, r, b = _screen_area((rc.left, rc.top, rc.right, rc.bottom))
    size = getattr(_u32, "GetSystemMetrics", lambda i: 0)
    f = size(32) + size(92)  # SM_CXSIZEFRAME + SM_CXPADDEDBORDER
    return l - f, t - f, r + f, b + f


def _work_area(hm):
    """rcWork (l, t, r, b) of monitor handle hm, else None."""
    mon_info = getattr(_u32, "GetMonitorInfoW", None)
    mi = _MONITORINFO(ctypes.sizeof(_MONITORINFO))
    try:
        if hm and mon_info and mon_info(hm, ctypes.byref(mi)):
            w = mi.rcWork
            return w.left, w.top, w.right, w.bottom
    except Exception:
        pass
    return None


def _chromium_box(rect, zoomed):
    """Screen region Chromium's occlusion tracker uses for a root window whose GetWindowRect was `rect`: a maximized
    window only spans its monitor's work area, and nothing outside the virtual screen counts."""
    if zoomed:
        from_rect = getattr(_u32, "MonitorFromRect", None)
        try:
            work = _work_area(from_rect and from_rect(ctypes.byref(ctypes.wintypes.RECT(*rect)), 2))
        except Exception:
            work = None
        if work:
            rect = _adjust_to_fit(rect, work)
    vx0, vy0, vx1, vy1 = _virtual_bounds()
    return max(rect[0], vx0), max(rect[1], vy0), min(rect[2], vx1), min(rect[3], vy1)


def _see_through(x):
    """Does this window let see what is behind it, or can we not tell? Click-through, layered unless it is fully opaque
    without a color key, not a rectangle, or cloaked."""
    ex = getattr(_u32, "GetWindowLongW", lambda *a: 0)(x, -20) & 0xFFFFFFFF
    if ex & 0x20:                                    # WS_EX_TRANSPARENT
        return True
    if ex & 0x80000:                                 # WS_EX_LAYERED
        alpha, flags = ctypes.c_ubyte(0), _W.DWORD(0)
        get_attr = getattr(_u32, "GetLayeredWindowAttributes", None)
        try:
            ok = bool(get_attr and get_attr(x, None, ctypes.byref(alpha), ctypes.byref(flags)))
        except Exception:
            ok = False
        if not ok or (flags.value & 2 and alpha.value < 255) or flags.value & 1:  # LWA_ALPHA < 255 / LWA_COLORKEY
            return True
    rgn_box = getattr(_u32, "GetWindowRgnBox", None)
    if rgn_box:
        try:
            if rgn_box(x, ctypes.byref(ctypes.wintypes.RECT())) == 3:  # COMPLEXREGION
                return True
        except Exception:
            pass
    try:
        return _is_cloaked(x)
    except Exception:
        return False


def _occluder_rect(x):
    """(l, t, r, b) that top-level window x occludes for Chromium's NativeWindowOcclusionTrackerWin, else None.
    Mirrors gfx::IsWindowVisibleAndFullyOpaque, so a ghost slot winhands calls uncovered is one where Blink keeps
    painting and handling input: the primary taskbar (Shell_TrayWnd) DOES occlude; other tool windows (incl.
    secondary-monitor taskbars), click-through, cloaked and non-Chromium popup windows never do; layered windows only
    when fully opaque without a color key; a maximized window only over its monitor's work area (its invisible
    resize border overhangs the taskbar and neighbouring monitors)."""
    if getattr(_u32, "IsIconic", lambda _: 0)(x):
        return None
    cls = _class_name(x)
    if cls in _DESKTOP_CLASSES:
        return None
    get_long = getattr(_u32, "GetWindowLongW", lambda *a: 0)
    ex = get_long(x, -20) & 0xFFFFFFFF
    if ex & 0x80 and cls != "Shell_TrayWnd":         # WS_EX_TOOLWINDOW
        return None
    if _see_through(x):
        return None
    r = ctypes.wintypes.RECT()
    if not _u32.GetWindowRect(x, ctypes.byref(r)) or r.right <= r.left or r.bottom <= r.top:
        return None
    if (get_long(x, -16) & 0x80000000 and not cls.startswith("Chrome_WidgetWin_")    # WS_POPUP
            and cls != "Shell_TrayWnd"):
        return None
    rect = (r.left, r.top, r.right, r.bottom)
    if getattr(_u32, "IsZoomed", lambda _: 0)(x):
        mon_from = getattr(_u32, "MonitorFromWindow", None)
        try:
            work = _work_area(mon_from and mon_from(x, 2))  # MONITOR_DEFAULTTONEAREST
        except Exception:
            work = None
        if work:
            rect = _adjust_to_fit(rect, work)
    return rect


def _rect_covered(box, target_hwnd=0, stop_after=0, only=None, hwnds=None):
    """True when windows Chromium counts as occluding (see _occluder_rect) completely cover `box`
    (single window or vertical union of stacked windows along a strip).
    target_hwnd > 0: check only windows strictly above target_hwnd in Z-order (current position).
    target_hwnd < 0: check all windows except -target_hwnd (predicts occlusion once parked at HWND_BOTTOM).
    target_hwnd == 0: check all windows.
    stop_after > 0: check windows up to and including stop_after (predicts occlusion slotted right behind stop_after).
    only: optional set/collection of hwnds to consider (e.g. windows originally above a ghosted browser).
    hwnds: optional pre-captured _top_hwnds() list to avoid redundant EnumWindows scans."""
    bx0, by0, bx1, by1 = box
    if bx1 <= bx0 or by1 <= by0:
        return True
    if hwnds is None:
        try:
            hwnds = _top_hwnds()
        except Exception:
            return False
    skip = -target_hwnd if target_hwnd < 0 else 0
    intervals = []
    for x in hwnds:
        if target_hwnd > 0 and x == target_hwnd:
            break
        if not ((skip and x == skip) or (only is not None and x not in only)):
            rc = _occluder_rect(x)
            if rc and rc[0] <= bx0 and rc[2] >= bx1 and rc[3] > by0 and rc[1] < by1:
                if rc[1] <= by0 and rc[3] >= by1:
                    return True
                intervals.append((max(by0, rc[1]), min(by1, rc[3])))
        if stop_after and x == stop_after:
            break
    if not intervals:
        return False
    intervals.sort()
    cov = by0
    for s, e in intervals:
        if s > cov:
            return False
        if e > cov:
            cov = e
            if cov >= by1:
                return True
    return cov >= by1


_RECT_COVERED_ORIG = _rect_covered


def _uncovered(h, box):
    """Is some part of the screen box, all of it on window h, not under the windows in front of h? Any of them counts, a
    borderless game too (_rect_covered only knows what Chromium takes as a cover)."""
    left = [box]
    for x in _top_hwnds():
        if x == h:
            break
        r = ctypes.wintypes.RECT()
        if _u32.IsIconic(x) or _see_through(x) or not _frame_rect(x, r):
            continue
        parts = []
        for a, b, c, d in left:
            u0, v0, u1, v1 = max(a, r.left), max(b, r.top), min(c, r.right), min(d, r.bottom)
            parts += [(a, b, c, d)] if u1 <= u0 or v1 <= v0 else [
                p for p in ((a, b, c, v0), (a, v1, c, d), (a, v0, u0, v1), (u1, v0, c, v1)) if p[0] < p[2] and p[1] < p[3]]
        left = parts
        if not left:
            return False
    return True


def _in_sight(h, box):
    """Does any part of the screen box show window h? By the windows in front of it, and also point by point: one of
    them can let see through without saying so."""
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return False
    if _uncovered(h, box):
        return True
    xs, ys = ((*range(a, b, max(8, (b - a) // 40)), b - 1) for a, b in ((x0, x1), (y0, y1)))
    root = lambda w: _u32.GetAncestor(w, 2) or w  # GA_ROOT
    return any(root(_u32.WindowFromPoint(_W.POINT(x, y))) == h for y in ys for x in xs)


def _is_cloaked(h):
    """Is it hidden by Windows: on another virtual desktop, or a suspended store app?"""
    get, cloaked = getattr(_dwm, "DwmGetWindowAttribute", None), ctypes.c_int(0)
    return bool(get and get(h, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value)  # DWMWA_CLOAKED


def _is_occluded(h, ghost=False):
    """True when a non-foreground window's visible monitor area is completely covered by opaque windows above it."""
    if not h or h == getattr(_u32, "GetForegroundWindow", lambda: 0)():
        return False
    r = ctypes.wintypes.RECT()
    ok = bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r))) if ghost else _frame_rect(h, r)
    if not ok:
        return False
    vx0, vy0, vx1, vy1 = _virtual_bounds()
    ix0, iy0, ix1, iy1 = max(r.left, vx0), max(r.top, vy0), min(r.right, vx1), min(r.bottom, vy1)
    if ix1 <= ix0 or iy1 <= iy0:
        return True
    return _rect_covered((ix0, iy0, ix1, iy1), target_hwnd=h)


def _is_parked_rect(r, h=0):
    """True when a window sits at a winhands Ghost Mode parking coordinate (Win32 -16000 or Chromium 1px edge)."""
    if r.left <= -30000:  # Windows IsIconic minimized sentinel (-32000), not a ghost
        return False
    if r.left <= -15000:
        return True
    gx, _, _ = _virtual_edge()
    vx0, _, _, _ = _virtual_bounds()
    if r.left >= gx - 2:
        return True
    if r.left < vx0 and r.right > r.left and r.right <= vx0 + 2:
        return True
    return False


def _screen_area(rect):
    """Work area of the monitor nearest to `rect`, else the whole virtual screen."""
    near = getattr(_u32, "MonitorFromRect", None)
    try:
        area = _work_area(near and near(ctypes.byref(ctypes.wintypes.RECT(*rect)), 2))
    except Exception:
        area = None
    return area or _virtual_bounds()


def _on_screen(rect):
    """Can the user see and grab a window at `rect`? A sliver at the edge of a monitor does not count."""
    x0, y0, x1, y1 = rect
    ax0, ay0, ax1, ay1 = _screen_area(rect)
    return (min(x1, ax1) - max(x0, ax0) >= min(240, x1 - x0)
            and min(y1, ay1) - max(y0, ay0) >= min(120, y1 - y0))


def _mouse_on(h):
    """Is the user clicking or dragging window h itself? Then they see it, and it is where they want it."""
    r, p = ctypes.wintypes.RECT(), inputs._cursor()
    if _u32.GetAsyncKeyState(1) & 0x8000 or _u32.GetAsyncKeyState(2) & 0x8000:
        return True
    return bool(p and _u32.GetWindowRect(h, ctypes.byref(r)) and r.left <= p[0] < r.right and r.top <= p[1] < r.bottom)


# ---------- ghost journal: windows a killed winhands left off-screen get their place back ----------

_GHOST_DIR = pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home()) / "winhands"


def _alive_pid(pid):
    h = _mk.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = _W.DWORD()
        return bool(_mk.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        _mk.CloseHandle(h)


SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
SWITCHERS = SHELL_CLASSES | {"XamlExplorerHostIslandWindow", "MultitaskingViewFrame", "TaskListThumbnailWnd",
                             "ForegroundStaging", "TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow"}


_mu.SetPropW.argtypes, _mu.SetPropW.restype = (_W.HWND, _W.LPCWSTR, _W.HANDLE), _W.BOOL
_mu.GetPropW.argtypes, _mu.GetPropW.restype = (_W.HWND, _W.LPCWSTR), _W.HANDLE
_mu.RemovePropW.argtypes, _mu.RemovePropW.restype = (_W.HWND, _W.LPCWSTR), _W.HANDLE
_gil_users = [0, None]


def _fast_gil(on):
    """While winhands watches windows, its hook threads get the GIL within 1 ms (default 5 ms)."""
    if on:
        if not _gil_users[0]:
            _gil_users[1] = sys.getswitchinterval()
            sys.setswitchinterval(0.001)
        _gil_users[0] += 1
    elif _gil_users[0]:
        _gil_users[0] -= 1
        if not _gil_users[0] and _gil_users[1]:
            sys.setswitchinterval(_gil_users[1])

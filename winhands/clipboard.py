"""The user's clipboard: read it, lend it to a paste and give it back."""
import contextlib, ctypes, ctypes.wintypes, os, threading, time

from . import common, winapi

_W = ctypes.wintypes


_CLIP_STANDARD_HGLOBAL = frozenset({1, 7, 8, 13, 15, 16, 17})  # TEXT, OEMTEXT, DIB, UNICODETEXT, HDROP, LOCALE, DIBV5
_CLIP_SKIP_NAMES = frozenset({"DataObject", "Ole Private Data", "Embed Source", "Embedded Object",
                              "Link Source", "ObjectLink", "OwnerLink"})
_CLIP_MAX_FORMAT_BYTES = 256 * 1024 * 1024  # a screenshot of two 4K monitors is 66 MB, in two formats
_CLIP_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_CLIP_MUTEX_NAME = "Local\\winhands-clipboard"
PASTE_READ_TIMEOUT = 3.0  # s paste() waits for the app to read the clipboard before restoring the user's
_CLIP_HISTORY_FORMATS = None


def _clip_history_formats():
    global _CLIP_HISTORY_FORMATS
    if _CLIP_HISTORY_FORMATS is None:
        _CLIP_HISTORY_FORMATS = (
            (winapi._mu.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing"), b"\x01\x00\x00\x00"),
            (winapi._mu.RegisterClipboardFormatW("CanIncludeInClipboardHistory"), b"\x00\x00\x00\x00"),
            (winapi._mu.RegisterClipboardFormatW("CanUploadToCloudClipboard"), b"\x00\x00\x00\x00"),
        )
    return _CLIP_HISTORY_FORMATS


def _clip_put_bytes(fmt, raw):
    if not fmt or not raw:
        return False
    h = winapi._mk.GlobalAlloc(0x0002, len(raw))  # GMEM_MOVEABLE
    if not h:
        return False
    p = winapi._mk.GlobalLock(h)
    if not p:
        winapi._mk.GlobalFree(h)
        return False
    try:
        ctypes.memmove(p, raw, len(raw))
    finally:
        winapi._mk.GlobalUnlock(h)
    if not winapi._mu.SetClipboardData(fmt, h):
        winapi._mk.GlobalFree(h)
        return False
    return True


def _clip_format_name(fmt):
    buf = ctypes.create_unicode_buffer(256)
    n = winapi._mu.GetClipboardFormatNameW(fmt, buf, 256)
    return buf.value[:n] if n > 0 else ""


@contextlib.contextmanager
def _clip_lock(timeout=20.0, stop=None, name=None):
    """Cross-process Windows named mutex around clipboard read/write/restore so concurrent winhands
    sessions never cross-contaminate copy()/paste() data. Auto-recovers on WAIT_ABANDONED."""
    hm = winapi._mk.CreateMutexW(None, False, name or _CLIP_MUTEX_NAME)
    if not hm:
        yield
        return
    acquired = False
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while True:
            if stop:
                stop()
            rem_ms = max(0, min(50, int((deadline - time.monotonic()) * 1000)))
            rc = winapi._mk.WaitForSingleObject(hm, rem_ms)
            if rc in (0, 0x00000080):  # WAIT_OBJECT_0 | WAIT_ABANDONED
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise common.WindowBusy("clipboard is busy (another winhands session is copying/pasting)")
        yield
    finally:
        if acquired:
            winapi._mk.ReleaseMutex(hm)
        winapi._mk.CloseHandle(hm)


def _open_clip():
    for _ in range(6):
        if winapi._mu.OpenClipboard(None):
            return True
        time.sleep(0.01)
    return False


def _clip_get():
    """Current CF_UNICODETEXT clipboard text, or None if unavailable / non-text."""
    if not winapi._mu.IsClipboardFormatAvailable(13) or not _open_clip():
        return None
    try:
        h = winapi._mu.GetClipboardData(13)
        if not h:
            return None
        p = winapi._mk.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            winapi._mk.GlobalUnlock(h)
    finally:
        winapi._mu.CloseClipboard()


def _clip_set(text):
    """Write text to the Windows clipboard (CF_UNICODETEXT)."""
    if not _open_clip():
        raise OSError("could not open Windows clipboard")
    try:
        data = (str(text) + "\x00").encode("utf-16-le")
        winapi._mu.EmptyClipboard()
        if not _clip_put_bytes(13, data):
            raise OSError("SetClipboardData failed")
    finally:
        winapi._mu.CloseClipboard()


_CLIP_GET_ORIG = _clip_get
_CLIP_SET_ORIG = _clip_set


def _clip_set_transient(text):
    """Write temporary clipboard text excluded from Windows Clipboard History (Win+V) and Cloud Clipboard."""
    if _clip_set is not _CLIP_SET_ORIG:
        _clip_set(text)
        return
    if not _open_clip():
        raise OSError("could not open Windows clipboard")
    try:
        data = (str(text) + "\x00").encode("utf-16-le")
        winapi._mu.EmptyClipboard()
        if not _clip_put_bytes(13, data):
            raise OSError("SetClipboardData failed")
        for fmt, raw in _clip_history_formats():
            _clip_put_bytes(fmt, raw)
    finally:
        winapi._mu.CloseClipboard()


class ClipboardTooBig(RuntimeError):
    pass


def _clip_save():
    """Snapshot all copyable HGLOBAL clipboard formats (text, DIB/DIBV5 screenshots, HDROP files, HTML,
    RTF, PNG, custom registered formats) so copy()/paste() never wipes non-text user clipboard content.
    Raises when something is too big to keep: using the clipboard would lose it."""
    if _clip_get is not _CLIP_GET_ORIG or _clip_set is not _CLIP_SET_ORIG:
        return ("__text__", _clip_get())
    if not _open_clip():
        return None
    saved, total = [], 0
    try:
        fmt = winapi._mu.EnumClipboardFormats(0)
        while fmt:
            copyable = fmt in _CLIP_STANDARD_HGLOBAL or (
                0xC000 <= fmt <= 0xFFFF and _clip_format_name(fmt) not in _CLIP_SKIP_NAMES
            )
            if copyable:
                h = winapi._mu.GetClipboardData(fmt)
                if h:
                    sz = winapi._mk.GlobalSize(h)
                    if sz > _CLIP_MAX_FORMAT_BYTES or total + sz > _CLIP_MAX_TOTAL_BYTES:
                        raise ClipboardTooBig(f"the user's clipboard holds {sz >> 20} MB, too much to keep and put back: "
                                              "nothing was done. Ask the user to copy something smaller, then try "
                                              "again")
                    if sz > 0:
                        p = winapi._mk.GlobalLock(h)
                        if p:
                            try:
                                saved.append((fmt, ctypes.string_at(p, sz)))
                                total += sz
                            finally:
                                winapi._mk.GlobalUnlock(h)
            fmt = winapi._mu.EnumClipboardFormats(fmt)
        return saved
    finally:
        winapi._mu.CloseClipboard()


def _clip_restore(snap, wait=2.0):
    """Restore a snapshot returned by _clip_save() atomically inside one OpenClipboard transaction."""
    if snap is None:
        return
    if isinstance(snap, tuple) and len(snap) == 2 and snap[0] == "__text__":
        if snap[1] is not None:
            _clip_set(snap[1])
        return
    end = time.monotonic() + wait
    for attempt in range(100):
        if _open_clip():
            break
        if attempt == 99 or time.monotonic() >= end:
            raise OSError("could not open Windows clipboard to restore it")
        time.sleep(0.02)
    try:
        winapi._mu.EmptyClipboard()
        for fmt, raw in snap:
            _clip_put_bytes(fmt, raw)
    finally:
        winapi._mu.CloseClipboard()


def _clip_foreign(ours, h=0):
    """Does the clipboard hold something that winhands did not put there? `ours`: the texts it wrote or asked the page
    to copy. It means the user copied something in the meantime: that is what they expect to paste next. What the
    program of window h (the one winhands works in) wrote is a late answer to winhands, unless the user is in it."""
    for _ in range(5):
        if _PASTE_OFFER is not None and _PASTE_OFFER.hwnd and winapi._mu.GetClipboardOwner() == _PASTE_OFFER.hwnd:
            return False
        if not winapi._mu.CountClipboardFormats():
            return False  # empty: nothing of theirs to lose
        owner = winapi._mu.GetClipboardOwner() if h else 0
        if owner and winapi._pid(owner) == winapi._pid(h) != winapi._pid(winapi._u32.GetForegroundWindow() or 0):
            return False
        text = _clip_get()
        if text is not None:
            return text not in ours
        if not winapi._mu.IsClipboardFormatAvailable(13):
            return True   # an image, files...
        time.sleep(0.03)  # an app is writing it right now
    return True


def _clip_same_app(h):
    """Was the clipboard written by the program of window h? With the user in another window of that browser it can be
    their copy or a late answer of the page: only what the page answers next tells."""
    owner = winapi._mu.GetClipboardOwner()
    return bool(owner and winapi._pid(owner) == winapi._pid(h))


def _clip_keep(prev, ours, h=0):
    """What to give back at the end: a newer copy of the user's when there is one, else `prev`."""
    if _clip_foreign(ours, h):
        try:
            new = _clip_save()
        except ClipboardTooBig:  # the user's copy stays where it is
            raise ClipboardTooBig("the user copied something too big to keep while winhands was using the clipboard, so it "
                                  "stopped half-way: check the field before trying again") from None
        return prev if new is None else new
    return prev


def _clip_give_back(prev, ours, h=0):
    """Put the user's clipboard back, unless they copied something else while winhands used it."""
    if not _clip_foreign(ours, h):
        _clip_restore(prev)


def _clip_by_user(h):
    """Was the clipboard just written by the program the user is in, and not by the one window h belongs to?"""
    owner, fg = winapi._mu.GetClipboardOwner(), winapi._u32.GetForegroundWindow()
    pid = winapi._pid(owner) if owner else 0
    return bool(pid and fg and pid == winapi._pid(fg) and pid != winapi._pid(h))


class _OfferEvent(threading.Event):
    foreign_read = False


class _PasteOffer:
    """Clipboard owner (a message-only window on its own thread) that offers paste() text by delayed rendering:
    the clipboard holds only a promise of CF_UNICODETEXT, and the moment the target app really reads it Windows
    sends WM_RENDERFORMAT here. paste() restores the user's clipboard only after that read. A fixed sleep raced
    busy background pages: Power Apps Studio read the clipboard after the restore and pasted the user's previous
    clipboard instead of the formula."""

    def __init__(self):
        self.hwnd, self.data = 0, None
        self.target_pid = 0
        self.foreign_read = False
        self.read = _OfferEvent()
        self._proc = winapi._WNDPROC(self._wndproc)  # kept alive for the window's whole life
        self._ready = threading.Event()
        threading.Thread(target=self._loop, daemon=True, name="winhands-clipboard").start()
        self._ready.wait(2)

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == 0x0305:                    # WM_RENDERFORMAT: the reader holds the clipboard open; just set it
            if wp == 13 and self.data is not None:
                _clip_put_bytes(13, self.data)
                tpid = getattr(self, "target_pid", 0)
                if tpid:
                    try:
                        reader = winapi._mu.GetOpenClipboardWindow()
                        rpid = winapi._pid(reader) if reader else 0
                        if rpid and rpid != tpid:
                            self.foreign_read = True
                            self.read.foreign_read = True
                    except Exception:
                        pass
                self.read.set()
            return 0
        if msg == 0x0306:                    # WM_RENDERALLFORMATS: our window is going away while still the owner
            if self.data is not None and winapi._mu.OpenClipboard(hwnd):
                try:
                    if winapi._mu.GetClipboardOwner() == hwnd:
                        _clip_put_bytes(13, self.data)
                finally:
                    winapi._mu.CloseClipboard()
            return 0
        if msg == 0x0307:                    # WM_DESTROYCLIPBOARD: someone else took the clipboard
            self.data = None
            return 0
        return winapi._mu.DefWindowProcW(hwnd, msg, wp, lp)

    def _loop(self):
        try:
            winapi._mu.DefWindowProcW.argtypes = (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM)
            winapi._mu.DefWindowProcW.restype = ctypes.c_ssize_t
            winapi._mu.RegisterClassW.argtypes, winapi._mu.RegisterClassW.restype = (ctypes.POINTER(winapi._WNDCLASS),), _W.ATOM
            winapi._mk.GetModuleHandleW.argtypes, winapi._mk.GetModuleHandleW.restype = (_W.LPCWSTR,), _W.HMODULE
            inst = winapi._mk.GetModuleHandleW(None)
            name = f"winhands-paste-{os.getpid()}"
            wc = winapi._WNDCLASS(lpfnWndProc=self._proc, hInstance=inst, lpszClassName=name)
            if winapi._mu.RegisterClassW(ctypes.byref(wc)) or ctypes.get_last_error() == 1410:
                self.hwnd = winapi._mu.CreateWindowExW(0, name, None, 0, 0, 0, 0, 0, _W.HWND(-3), None, inst, None) or 0
        finally:
            self._ready.set()                # HWND_MESSAGE parent above: never visible, never in Alt+Tab
        if not self.hwnd:
            return
        msg = ctypes.wintypes.MSG()
        while winapi._u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            winapi._u32.TranslateMessage(ctypes.byref(msg))
            winapi._u32.DispatchMessageW(ctypes.byref(msg))

    def offer(self, text, target_pid=0):
        """Promise text on the clipboard (kept out of Win+V history and Cloud Clipboard). Returns the Event that is
        set when an app reads it, or None when the clipboard could not be taken (caller falls back)."""
        if not self.hwnd:
            return None
        data = (str(text) + "\x00").encode("utf-16-le")
        self.target_pid = int(target_pid or 0)
        self.foreign_read = False
        self.read.foreign_read = False
        self.read.clear()
        for _ in range(6):
            if winapi._mu.OpenClipboard(self.hwnd):
                break
            time.sleep(0.01)
        else:
            return None
        try:
            winapi._mu.EmptyClipboard()             # makes our window the owner that receives WM_DESTROYCLIPBOARD
            self.foreign_read = False        # clear after EmptyClipboard: no late reader from a prior offer can race
            self.read.foreign_read = False
            self.read.clear()
            self.data = data                 # after EmptyClipboard: our own WM_DESTROYCLIPBOARD clears data
            winapi._mu.SetClipboardData(13, None)   # delayed rendering of CF_UNICODETEXT
            for fmt, raw in _clip_history_formats():
                _clip_put_bytes(fmt, raw)
            ok = bool(winapi._mu.IsClipboardFormatAvailable(13))
        finally:
            winapi._mu.CloseClipboard()
        return self.read if ok else None


_PASTE_OFFER = None


def _clip_offer(text, target_pid=0):
    """Delayed-render text for paste() -> Event set once the target app reads it, or None (use a timed paste)."""
    global _PASTE_OFFER
    if _clip_set is not _CLIP_SET_ORIG:
        return None
    try:
        if _PASTE_OFFER is None:
            _PASTE_OFFER = _PasteOffer()
        return _PASTE_OFFER.offer(text, target_pid=target_pid)
    except Exception:
        return None


def _menu_text(t):
    """Menu item text as people say it: no '&' mnemonic, no shortcut after the tab, no trailing '...', any case."""
    return t.split("\t")[0].replace("&", "").strip().rstrip(".…").lower()

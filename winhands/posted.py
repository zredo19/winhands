"""Posted-message background session: the fallback route when the own native host cannot drive a window.

The native host (BackgroundMouse.exe + OwnTargetInput.dll) is the robust route: its hooks give the target a
consistent private cursor, keyboard and focus state. It refuses some windows, though: WinUI apps (Win11 Notepad)
reject modifier chords, shell file dialogs reject the attachment, and a rejected input leaves the DLL inert in
that process until it restarts. PostedSession keeps those windows usable in the background with plain window
messages (WM_MOUSEMOVE / WM_*BUTTON* / WM_MOUSEWHEEL / WM_KEYDOWN / WM_CHAR posted to the right child), the
approach of the "virtual mouse" PR: never SendInput, never SetForegroundWindow, never the user's cursor.

It speaks the same small protocol as NativeSession (`request(method, params)` with move / button / scroll / key /
text / input_status), so background_actions, the UIA helpers, pause/resume and teardown work unchanged.
Modifier chords: while a modifier is held, our thread attaches to the target thread's input queue and sets its
keyboard state, so the target's TranslateMessage/GetKeyState see Ctrl/Shift/Alt; it detaches on release.
"""
import ctypes
import threading
import uuid
from ctypes import wintypes as W

from .background import BackgroundPaused, BackgroundProtocolError, _NativeIdentity

_u32 = ctypes.WinDLL('user32', use_last_error=True)
_k32 = ctypes.WinDLL('kernel32', use_last_error=True)


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [('cbSize', W.DWORD), ('flags', W.DWORD), ('hwndActive', W.HWND), ('hwndFocus', W.HWND),
                ('hwndCapture', W.HWND), ('hwndMenuOwner', W.HWND), ('hwndMoveSize', W.HWND),
                ('hwndCaret', W.HWND), ('rcCaret', W.RECT)]


for _f, _a, _r in (
    (_u32.PostMessageW, (W.HWND, W.UINT, W.WPARAM, W.LPARAM), W.BOOL),
    (_u32.IsWindow, (W.HWND,), W.BOOL),
    (_u32.IsWindowVisible, (W.HWND,), W.BOOL),
    (_u32.EnumChildWindows, (W.HWND, ctypes.c_void_p, W.LPARAM), W.BOOL),
    (_u32.IsChild, (W.HWND, W.HWND), W.BOOL),
    (_u32.GetAncestor, (W.HWND, W.UINT), W.HWND),
    (_u32.ScreenToClient, (W.HWND, ctypes.POINTER(W.POINT)), W.BOOL),
    (_u32.ChildWindowFromPointEx, (W.HWND, W.POINT, W.UINT), W.HWND),
    (_u32.GetClassNameW, (W.HWND, W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.GetWindowThreadProcessId, (W.HWND, ctypes.POINTER(W.DWORD)), W.DWORD),
    (_u32.GetGUIThreadInfo, (W.DWORD, ctypes.POINTER(_GUITHREADINFO)), W.BOOL),
    (_u32.AttachThreadInput, (W.DWORD, W.DWORD, W.BOOL), W.BOOL),
    (_u32.GetKeyboardState, (ctypes.POINTER(ctypes.c_ubyte),), W.BOOL),
    (_u32.SetKeyboardState, (ctypes.POINTER(ctypes.c_ubyte),), W.BOOL),
    (_u32.MapVirtualKeyW, (W.UINT, W.UINT), W.UINT),
    (_k32.GetCurrentThreadId, (), W.DWORD),
):
    _f.argtypes, _f.restype = _a, _r

WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x0200, 0x020A, 0x020E
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP, WM_CHAR = 0x0100, 0x0101, 0x0104, 0x0105, 0x0102
BUTTONS = {'left': (0x0201, 0x0202, 0x0001), 'right': (0x0204, 0x0205, 0x0002), 'middle': (0x0207, 0x0208, 0x0010)}
MODIFIERS = {0x10: (0xA0,), 0x11: (0xA2,), 0x12: (0xA4,), 0xA0: (0x10,), 0xA1: (0x10,), 0xA2: (0x11,),
             0xA3: (0x11,), 0xA4: (0x12,), 0xA5: (0x12,)}
# Ctrl chords on WinUI-hosted text (Win11 Notepad's RichEditD2DPT) as their own edit messages: that control ignores
# the keyboard state of posted keys. Classic controls get the real chord (their app's accelerators stay in charge).
EDIT_CHORDS = {0x41: (0x00B1, 0, -1),     # ctrl+a -> EM_SETSEL(0, -1)
               0x43: (0x0301, 0, 0),      # ctrl+c -> WM_COPY
               0x58: (0x0300, 0, 0),      # ctrl+x -> WM_CUT
               0x56: (0x0302, 0, 0),      # ctrl+v -> WM_PASTE
               0x5A: (0x00C7, 0, 0),      # ctrl+z -> EM_UNDO
               0x24: (0x00B1, 0, 0),      # ctrl+home -> caret to start
               0x23: (0x00B1, -1, -1)}    # ctrl+end -> caret to end
EXTENDED_VK = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0xA3, 0xA5, 0x5B, 0x5C, 0x6F, 0x90}


def _class(h):
    buf = ctypes.create_unicode_buffer(64)
    _u32.GetClassNameW(h, buf, 64)
    return buf.value


def _thread_of(h):
    return _u32.GetWindowThreadProcessId(h, None)


def _lparam_xy(x, y):
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


class PostedSession:
    """Background session over posted window messages (fallback route; same interface as NativeSession)."""

    route = 'posted'

    def __init__(self, target_hwnd, *, expected_pid, expected_start_ticks, reason=''):
        self._identity = _NativeIdentity(uuid.uuid4().hex, str(target_hwnd), expected_pid, str(expected_start_ticks))
        self.reason = reason
        self._lock = threading.RLock()
        self._state = 'ACTIVE'
        self._failed = self._closed = False
        self._attached = True
        self._epoch = 0
        self._pos = None              # virtual cursor (screen px)
        self._buttons = set()         # held mouse buttons
        self._mods = {}               # held modifier vk -> True
        self._focus = None            # child the agent clicked last: where its keys go (virtual focus)
        self._attached_tid = None     # target thread while modifiers are held
        self._kb_saved = None
        self._last_status = None

    @property
    def identity(self):
        return self._identity

    @property
    def state(self):
        return self._state

    @property
    def root(self):
        return int(self._identity.target_hwnd)

    # ---------- target windows ----------
    def _in_tree(self, h):
        root = self.root
        return bool(h) and (h == root or _u32.IsChild(root, h) or _u32.GetAncestor(h, 3) == root)  # GA_ROOTOWNER

    def _mouse_child(self, x, y):
        """Child that handles the mouse at screen (x, y): Chromium/Electron route everything through the
        top-level Chrome_WidgetWin_*; Win32 apps take it in the deepest visible enabled child."""
        root = self.root
        if _class(root).startswith(('Chrome_WidgetWin_', 'MozillaWindowClass')):
            return root
        cur = root
        for _ in range(16):
            pt = W.POINT(round(x), round(y))
            _u32.ScreenToClient(cur, ctypes.byref(pt))
            nxt = _u32.ChildWindowFromPointEx(cur, pt, 0x0001 | 0x0002)  # CWP_SKIPINVISIBLE | CWP_SKIPDISABLED
            if not nxt or nxt == cur or _class(nxt) in ('Intermediate D3D Window',):
                break
            cur = nxt
        return cur

    def _text_child(self):
        """Deepest visible text control of the target (WinUI hosts like Win11 Notepad report a hidden
        InputSiteWindowClass as focus; their RichEditD2DPT is what takes the keys)."""
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, W.HWND, W.LPARAM)
        def each(h, _):
            if _u32.IsWindowVisible(h) and _class(h).lower().startswith(('richedit', 'edit', 'scintilla')):
                found.append(h)
            return True
        _u32.EnumChildWindows(self.root, each, 0)
        return found[-1] if found else None

    def _key_child(self):
        """Window that receives keys: the child the agent clicked last (virtual focus), else the target thread's
        focus window when visible and inside the target tree, else its visible text control, else the root."""
        root = self.root
        if self._focus and _u32.IsWindow(self._focus) and self._in_tree(self._focus):
            return self._focus
        if _class(root).startswith(('Chrome_WidgetWin_', 'MozillaWindowClass')):
            return root
        info = _GUITHREADINFO(ctypes.sizeof(_GUITHREADINFO))
        focus = info.hwndFocus if (_u32.GetGUIThreadInfo(_thread_of(root), ctypes.byref(info))
                                   and self._in_tree(info.hwndFocus) and _u32.IsWindowVisible(info.hwndFocus)) else None
        if focus and _class(focus).lower().startswith(('richedit', 'edit', 'scintilla')):
            return focus
        return self._text_child() or focus or root

    def focus_at(self, x, y):
        """Virtual focus to the child at screen (x, y): the element a UIA helper just set/typed/clicked, so the
        next keys (Enter after filling a file dialog's name box) reach it, not another control."""
        ch = self._mouse_child(int(x), int(y))
        if ch and self._in_tree(ch):
            self._focus = ch

    def _post(self, h, msg, wp, lp):
        if not _u32.IsWindow(h) or not _u32.PostMessageW(h, msg, wp, lp):
            self._failed = True
            raise BackgroundProtocolError(f'Posted input could not reach window {h} (closed or elevated); no automatic retry')

    def _mk(self):
        mk = 0
        for b in self._buttons:
            mk |= BUTTONS[b][2]
        if self._mods.get(0x10):
            mk |= 0x0004   # MK_SHIFT
        if self._mods.get(0x11):
            mk |= 0x0008   # MK_CONTROL
        return mk

    def _mouse(self, msg, wp_extra=0):
        if self._pos is None:
            raise ValueError('Move cursor inside target before clicking')
        x, y = self._pos
        ch = self._mouse_child(x, y)
        pt = W.POINT(x, y)
        _u32.ScreenToClient(ch, ctypes.byref(pt))
        self._post(ch, msg, self._mk() | wp_extra, _lparam_xy(pt.x, pt.y))

    # ---------- keyboard state for chords ----------
    def _apply_mods(self):
        """Hold the target thread's keyboard state while modifiers are down (attach on first, detach on last)."""
        held = [vk for vk, down in self._mods.items() if down]
        tid_t = _thread_of(self.root)
        me = _k32.GetCurrentThreadId()
        if held and self._attached_tid is None and tid_t and tid_t != me:
            if _u32.AttachThreadInput(me, tid_t, True):
                self._attached_tid = tid_t
                saved = (ctypes.c_ubyte * 256)()
                _u32.GetKeyboardState(saved)
                self._kb_saved = saved
        if self._attached_tid is not None:
            state = (ctypes.c_ubyte * 256)()
            ctypes.memmove(state, self._kb_saved, 256)
            for vk in held:
                for v in (vk, *MODIFIERS.get(vk, ())):
                    state[v] = 0x80
            _u32.SetKeyboardState(state)
        if not held:
            self._release_kb()

    def _release_kb(self):
        if self._attached_tid is not None:
            try:
                if self._kb_saved is not None:
                    _u32.SetKeyboardState(self._kb_saved)
            finally:
                _u32.AttachThreadInput(_k32.GetCurrentThreadId(), self._attached_tid, False)
                self._attached_tid, self._kb_saved = None, None

    def _key(self, vk, action, extended=False):
        vk = int(vk)
        down = action == 'down'
        canon = {0xA0: 0x10, 0xA1: 0x10, 0xA2: 0x11, 0xA3: 0x11, 0xA4: 0x12, 0xA5: 0x12}.get(vk, vk)
        if canon in (0x10, 0x11, 0x12):
            self._mods[canon] = down
            self._apply_mods()
        child = self._key_child()
        if vk == 0x0D and not any(self._mods.values()) and _class(self.root) == '#32770':
            if down:  # dialogs take Enter through IsDialogMessage, which ignores posted keys: IDOK is what it sends
                self._post(self.root, 0x0111, 1, 0)   # WM_COMMAND(IDOK, BN_CLICKED)
            return
        if (canon not in (0x10, 0x11, 0x12) and self._mods.get(0x11) and not self._mods.get(0x12)
                and not self._mods.get(0x10) and vk in EDIT_CHORDS and _class(child) == 'RichEditD2DPT'):
            if down:
                msg, wp, lp = EDIT_CHORDS[vk]
                self._post(child, msg, wp & 0xFFFFFFFFFFFFFFFF, lp)  # WPARAM unsigned, LPARAM signed
            return
        sc = _u32.MapVirtualKeyW(vk, 0) & 0xFF
        ext = (1 << 24) if (extended or vk in EXTENDED_VK) else 0
        alt_only = self._mods.get(0x12) and not self._mods.get(0x11)
        lp = 1 | (sc << 16) | ext | ((1 << 29) if alt_only else 0) | ((0 if down else 3) << 30)
        msg = (WM_SYSKEYDOWN if down else WM_SYSKEYUP) if (alt_only or canon == 0x12) else (WM_KEYDOWN if down else WM_KEYUP)
        self._post(child, msg, vk, lp)

    def _text(self, s, child=None):
        h = child if child and self._in_tree(child) else self._key_child()
        for unit in (int.from_bytes(b, 'little') for b in (s.encode('utf-16-le')[i:i + 2] for i in range(0, len(s.encode('utf-16-le')), 2))):
            self._post(h, WM_CHAR, unit, 1)

    # ---------- NativeSession protocol ----------
    def _ready(self):
        if self._closed or self._failed:
            raise BackgroundProtocolError('Posted session closed or disarmed; no automatic retry')
        if self._state != 'ACTIVE':
            raise BackgroundPaused(f'Posted session is {self._state}; action not sent')

    def status(self):
        pos = {'x': self._pos[0], 'y': self._pos[1]} if self._pos else None
        return {'active': True, 'scope': 'posted-messages', 'route': 'posted', 'virtualPosition': pos,
                'cursorVisible': False, 'physicalIsolation': 'posted-messages', 'fallbackReason': self.reason}

    def attach(self):
        return self.status()

    def request(self, method, params=None):
        with self._lock:
            self._ready()
            p = dict(params or {})
            if method == 'input_status':
                pass
            elif method == 'move':
                self._pos = (int(p['x']), int(p['y']))
                self._mouse(WM_MOUSEMOVE)
            elif method == 'button':
                b = p['button']
                if b not in BUTTONS:
                    raise ValueError('button must be left, right or middle')
                down_m, up_m, flag = BUTTONS[b]
                if p['action'] == 'down':
                    self._buttons.add(b)
                    self._mouse(down_m)
                    if b == 'left':
                        self._focus = self._mouse_child(*self._pos)
                else:
                    self._buttons.discard(b)
                    self._mouse(up_m)
            elif method == 'scroll':
                if self._pos is None:
                    raise ValueError('Move cursor before scrolling')
                x, y = self._pos
                ch = self._mouse_child(x, y)
                wp = ((int(p['delta']) & 0xFFFF) << 16) | self._mk()
                self._post(ch, WM_MOUSEHWHEEL if p.get('horizontal') else WM_MOUSEWHEEL, wp, _lparam_xy(x, y))
            elif method == 'key':
                self._key(p['vkey'], p['action'], p.get('extended', False))
            elif method == 'text':
                child = p.get('childHwnd')
                self._text(p['text'], int(child) if child else None)
            elif method == 'raw_filter':
                return {'mode': 'disabled', 'active': False, 'supported': False, 'physicalFilter': 'unsupported',
                        'unsupportedReason': 'posted-messages'}
            elif method == 'cursor_theme':
                return {'supported': False, 'provider': p.get('provider')}
            else:
                raise ValueError(f'Unsupported posted session operation {method!r}')
            self._last_status = self.status()
            return self._last_status

    def peek_status(self):
        return self.status() if self._state == 'ACTIVE' and not self._closed else {}

    def raw_filter(self, enabled, profile=None):
        return self.request('raw_filter', {'enabled': enabled})

    def cursor_theme(self, provider, primary=None, secondary=None):
        return {'supported': False, 'provider': provider}

    def _release_all(self):
        for b in list(self._buttons):
            try:
                self._mouse(BUTTONS[b][1])
            except Exception:
                pass
        self._buttons.clear()
        for vk in [v for v, d in self._mods.items() if d]:
            try:
                self._key(vk, 'up')
            except Exception:
                pass
        self._mods.clear()
        self._release_kb()

    def pause(self, timeout=1.5):
        with self._lock:
            if self._closed:
                raise BackgroundProtocolError('Posted session closed; nothing left to pause')
            if self._state != 'PAUSED':
                self._release_all()
                self._focus = None
                self._epoch += 1
                self._state = 'PAUSED'
            return {'paused': True, 'session': self.identity.session, 'epoch': self._epoch, 'heldKeys': 0,
                    'heldButtons': 0, 'pendingVirtualWork': 0, 'physicalFilter': 'unsupported', 'releaseUncertain': []}

    def resume(self):
        with self._lock:
            if self._closed or self._failed or self._state != 'PAUSED':
                raise BackgroundProtocolError(f'Posted session is {self._state}; resume requires a pause')
            self._state, self._pos = 'ACTIVE', None
            return {'resumed': True, 'epoch': self._epoch, 'virtualStateReset': True, **self.status()}

    def close(self):
        with self._lock:
            if not self._closed:
                self._release_all()
                self._closed = self._failed = True
            return {'closed': True}


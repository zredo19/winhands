"""Ctrl+P pause hotkey for a background session, registered with RegisterHotKey (no global keyboard hook).

Chosen by the user over a session-long low-level hook, which anti-cheats can flag as a keylogger.
Windows swallows the Ctrl+P press and MOD_NOREPEAT drops its autorepeat, but the key-up of P still
reaches the foreground app (accepted limitation). Ctrl itself is never touched.

`on_press` runs on the listener's own message-loop thread, not inside a hook, so a slow pause or resume
never stalls system input; presses that arrive meanwhile wait in the queue.
"""
import ctypes
import threading
from ctypes import wintypes

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODIFIER_KEYS = (0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5)
_WM_QUIT, _WM_HOTKEY = 0x0012, 0x0312
_MOD_MAP = {'alt': (MOD_ALT, 'Alt'), 'ctrl': (MOD_CONTROL, 'Ctrl'), 'control': (MOD_CONTROL, 'Ctrl'),
            'shift': (MOD_SHIFT, 'Shift'), 'win': (MOD_WIN, 'Win')}
_KEY_VK = {'pause': (0x13, 'Pause'), 'space': (0x20, 'Space'), 'escape': (0x1B, 'Esc'), 'esc': (0x1B, 'Esc'),
           **{f'f{i}': (0x6F + i, f'F{i}') for i in range(1, 25)},
           **{c: (ord(c.upper()), c.upper()) for c in 'abcdefghijklmnopqrstuvwxyz0123456789'}}


def parse_hotkey(spec):
    """Parse a hotkey spec like 'Ctrl+Shift+P' -> (vk, modifiers, canonical_label)."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError('Pause hotkey spec must be a non-empty string like "Ctrl+P"')
    parts = [p.strip().lower() for p in spec.split('+') if p.strip()]
    if len(parts) < 2:
        raise ValueError(f'Pause hotkey {spec!r} needs at least one modifier and one key (e.g. "Ctrl+P")')
    mods, mod_labels, key_info = 0, [], None
    for part in parts[:-1]:
        if part not in _MOD_MAP:
            raise ValueError(f'Unknown pause hotkey modifier {part!r} in {spec!r}')
        bit, label = _MOD_MAP[part]
        if not mods & bit:
            mods |= bit
            mod_labels.append(label)
    key = parts[-1]
    if key not in _KEY_VK:
        raise ValueError(f'Unsupported pause hotkey key {key!r} in {spec!r}')
    vk, key_label = _KEY_VK[key]
    order = {'Ctrl': 0, 'Alt': 1, 'Shift': 2, 'Win': 3}
    mod_labels.sort(key=lambda lbl: order[lbl])
    return vk, mods, '+'.join([*mod_labels, key_label])

_user32 = ctypes.WinDLL('user32', use_last_error=True)
_kernel32 = ctypes.WinDLL('kernel32')
_user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
_user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.PeekMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
_user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
_user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class HotkeyConflict(RuntimeError):
    """Another program already holds the combination; declared when the session starts."""


class PauseHotkey:
    id = 0x5057

    def __init__(self, on_press, vk=0x50, modifiers=MOD_CONTROL):
        bits = modifiers & ~MOD_NOREPEAT if type(modifiers) is int else -1
        if type(vk) is not int or not 0 < vk < 255 or vk in _MODIFIER_KEYS or not 0 < bits <= 0xF:
            raise ValueError('Pause hotkey needs a non-modifier virtual key 1..254 and at least one of Alt/Ctrl/Shift/Win')
        self.vk, self.modifiers, self._on_press = vk, bits | MOD_NOREPEAT, on_press
        self.thread_id = self.thread_ident = self._thread = None

    @property
    def thread_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self.thread_alive:
            raise RuntimeError('Pause hotkey already started')
        ready, error = threading.Event(), []

        def loop():
            msg = wintypes.MSG()
            try:
                _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # own a queue before publishing the thread id
                self.thread_id, self.thread_ident = _kernel32.GetCurrentThreadId(), threading.get_ident()
                if not _user32.RegisterHotKey(None, self.id, self.modifiers, self.vk):
                    error.append(ctypes.get_last_error())
                    return
            finally:
                ready.set()
            try:
                while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == _WM_HOTKEY and msg.wParam == self.id:
                        try:
                            self._on_press()
                        except Exception:
                            pass  # a failed toggle must not unregister the user's way to pause
            finally:
                _user32.UnregisterHotKey(None, self.id)

        self._thread = threading.Thread(target=loop, name='winhands-pause-hotkey', daemon=True)
        self._thread.start()
        ready.wait()
        if error:
            self._thread.join()
            raise HotkeyConflict(f'Pause hotkey is already registered by another program (Win32 error {error[0]}); choose another key')

    def stop(self):
        if self.thread_alive:
            if not _user32.PostThreadMessageW(self.thread_id, _WM_QUIT, 0, 0):
                raise OSError(ctypes.get_last_error(), 'Cannot stop the pause hotkey thread')
            self._thread.join()

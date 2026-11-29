"""Ctrl+P pause hotkey via RegisterHotKey. Real Win32 registration and message loop; presses are simulated
by posting WM_HOTKEY to the listener thread, so no physical or injected input is ever produced."""
import ctypes
import threading

import pytest

from winhands.pause_hotkey import MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT, MOD_WIN, HotkeyConflict, PauseHotkey

WM_HOTKEY = 0x0312
VK_F24 = 0x87
UNLIKELY = MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_WIN  # nobody else holds Ctrl+Alt+Shift+Win+F24
user32 = ctypes.WinDLL('user32', use_last_error=True)


def listener(on_press, **kw):
    hotkey = PauseHotkey(on_press, vk=kw.pop('vk', VK_F24), modifiers=kw.pop('modifiers', UNLIKELY))
    hotkey.start()
    return hotkey


def press(hotkey, ident=None):
    assert user32.PostThreadMessageW(hotkey.thread_id, WM_HOTKEY, hotkey.id if ident is None else ident, 0)


def wait_presses(seen, count):
    for _ in range(200):
        if len(seen) >= count:
            return
        threading.Event().wait(0.01)
    raise AssertionError(f'expected {count} presses, saw {len(seen)}')


def test_each_hotkey_message_calls_back_once_on_the_listener_thread():
    seen = []
    hotkey = listener(lambda: seen.append(threading.get_ident()))
    try:
        press(hotkey)
        press(hotkey)
        wait_presses(seen, 2)
        assert seen == [hotkey.thread_ident] * 2
    finally:
        hotkey.stop()


def test_foreign_hotkey_ids_are_ignored():
    seen = []
    hotkey = listener(lambda: seen.append(1))
    try:
        press(hotkey, ident=hotkey.id + 1)
        press(hotkey)
        wait_presses(seen, 1)
        threading.Event().wait(0.05)
        assert seen == [1]
    finally:
        hotkey.stop()


def test_a_taken_combination_is_declared_at_start_and_freed_by_stop():
    first = listener(lambda: None)
    try:
        with pytest.raises(HotkeyConflict):
            listener(lambda: None)
    finally:
        first.stop()
    assert not first.thread_alive
    listener(lambda: None).stop()  # unregistered on stop: the combination is free again


def test_a_failing_callback_keeps_the_listener_alive():
    seen = []

    def flaky():
        seen.append(1)
        if len(seen) == 1:
            raise RuntimeError('supervisor hiccup')

    hotkey = listener(flaky)
    try:
        press(hotkey)
        press(hotkey)
        wait_presses(seen, 2)
    finally:
        hotkey.stop()


def test_defaults_are_exact_ctrl_p_without_autorepeat():
    hotkey = PauseHotkey(lambda: None)
    assert (hotkey.vk, hotkey.modifiers) == (0x50, MOD_CONTROL | MOD_NOREPEAT)


def test_key_and_modifiers_are_validated():
    for vk in (0, 0x11, 0xA2, 256, True, 'p'):
        with pytest.raises(ValueError):
            PauseHotkey(lambda: None, vk=vk)
    for modifiers in (0, 0x10, MOD_NOREPEAT, -1):
        with pytest.raises(ValueError):
            PauseHotkey(lambda: None, modifiers=modifiers)


def test_parse_hotkey_normalizes_and_validates():
    from winhands.pause_hotkey import parse_hotkey
    assert parse_hotkey('shift+ctrl+p') == (0x50, MOD_CONTROL | MOD_SHIFT, 'Ctrl+Shift+P')
    assert parse_hotkey('alt+f12') == (0x7B, MOD_ALT, 'Alt+F12')
    for bad in ('', 'p', 'bogus+p', 'ctrl+unknownkey'):
        with pytest.raises(ValueError):
            parse_hotkey(bad)

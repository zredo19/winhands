"""Drags of the background mouse and of the real one. What Windows does with them was seen in real apps: see
tests/test_real_apps.py. Here every Windows call is faked."""
import contextlib
import ctypes
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from winhands import inputs

WIN, CARD, OLE = 100, 200, 300                                    # a window at (1000, 500), a card in it at (1200, 700)


class Stopped(BaseException):
    pass


class _User32:
    """The app takes each message at once. ole_after: it starts Windows' own drag at that many moves with the button down."""
    def __init__(self, ole_after=None, answers=True):
        self.sent, self.held, self.ole_after, self.answers = [], False, ole_after, answers
        self.moves, self.ole, self.attached = 0, False, 0
        self.origin = {WIN: (1000, 500), CARD: (1200, 700)}

    def __getattr__(self, name):
        return lambda *a: 1

    def GetAncestor(self, h, kind):
        return WIN

    def GetWindowRect(self, h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = 1000, 500, 1800, 1100
        return 1

    def ScreenToClient(self, h, p):
        p._obj.x, p._obj.y = p._obj.x - self.origin[h][0], p._obj.y - self.origin[h][1]
        return 1

    def AttachThreadInput(self, a, b, on):
        self.attached += 1 if on else -1
        return 1

    def GetKeyboardState(self, buf):
        buf[1] = 0x80 if self.held else 0
        return 1

    def SetKeyboardState(self, buf):
        assert self.attached
        self.held = bool(buf[1] & 0x80)
        return 1

    def SendMessageTimeoutA(self, *a):
        return int(self.answers)

    def GetGUIThreadInfo(self, tid, g):
        g._obj.hwndCapture = OLE if self.ole else 0
        return 1

    def PostMessageW(self, h, msg, wp, lp):
        x, y = ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short(lp >> 16 & 0xFFFF).value
        if msg == 0x0200 and wp:
            self.moves += 1
            if self.ole_after and self.moves == self.ole_after:
                self.ole = True
                assert self.held, "Windows drops at once what is dragged with no button held"
        if self.ole and msg == 0x0202:
            self.sent.append("DROP")
        if msg == 0x0100 and wp == 0x1B:
            self.ole = False
        ox, oy = self.origin.get(h, (0, 0))
        self.sent.append((msg, x + ox, y + oy) if msg < 0x100 or msg >= 0x200 else (msg, wp))
        return 1


def _app(monkeypatch, stop_at=None, **kw):
    u, left = _User32(**kw), [stop_at]
    monkeypatch.setattr(inputs, "_u32", u)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: CARD)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "CLIPBRDWNDCLASS" if h == OLE else "Card")
    monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "sleep", lambda s: None)
    for name in ("on_move", "on_click", "on_action", "deny"):
        monkeypatch.setattr(inputs, name, None)

    def check():
        if left[0] is not None:
            left[0] -= 1
            if left[0] < 0:
                raise Stopped
    monkeypatch.setattr(inputs, "check", check)
    return u


def test_a_stopped_drag_ends_outside_the_window_and_not_just_outside_what_was_held(monkeypatch):
    """10 px beside a small card is still on the board: the card was dropped half-way."""
    u = _app(monkeypatch, stop_at=6)
    with pytest.raises(Stopped):
        inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.sent[-1] == (0x0202, 990, 490) and u.sent[-2] == (0x0200, 990, 490)
    assert not u.held and not u.attached


def test_a_drag_that_ends_drops_at_its_end(monkeypatch):
    u = _app(monkeypatch)
    inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.sent[-1] == (0x0202, 1700, 1000)
    assert not u.held and not u.attached


@pytest.mark.parametrize("stop_at", [None, 4])
def test_a_background_drag_never_drops_in_windows_own_drag_and_drop(monkeypatch, stop_at):
    """It follows the real mouse: whatever was held fell on what the user's cursor was on, in the user's window."""
    u = _app(monkeypatch, stop_at=stop_at, ole_after=2 if stop_at is None else 3)
    with pytest.raises(inputs.DragNotDone if stop_at is None else Stopped):
        inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert "DROP" not in u.sent and (0x0100, 0x1B) in u.sent and not u.ole
    assert u.moves < 6                                            # it ended there, not at the end of the path
    assert not u.held and not u.attached


def test_windows_own_drag_that_starts_with_the_last_move_is_cancelled_too(monkeypatch):
    for stop_at in (None, 1):                                     # stopped: the move out of the window starts it
        u = _app(monkeypatch, stop_at=stop_at, ole_after=1)
        with pytest.raises((inputs.DragNotDone, Stopped)):
            inputs.vdrag([(1210, 710), (1215, 712)], hwnd=WIN)
        assert (0x0100, 0x1B) in u.sent and not u.ole and not u.held


def test_no_drag_starts_in_an_app_that_does_not_answer(monkeypatch):
    u = _app(monkeypatch, answers=False)
    with pytest.raises(inputs.InputNotDelivered):
        inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.sent == []


def test_a_stop_during_the_clean_up_of_a_drag_does_not_leave_the_button_down(monkeypatch):
    u = _app(monkeypatch, stop_at=6)
    drain, left = inputs._drain, [1]

    def cut(*a):
        if u.moves > 1 and left[0]:
            left[0] = 0
            raise Stopped
        return drain(*a)
    monkeypatch.setattr(inputs, "_drain", cut)
    with pytest.raises(Stopped):
        inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.sent[-1][0] == 0x0202 and not u.held and not u.attached


def _real(monkeypatch, stop_at, held=(), fronts=(1, 1), ole=True, under=0, parents=None):
    did, left = [], [stop_at]
    parents = parents or {}

    def sleep(s):
        if left[0] is not None:
            left[0] -= 1
            if left[0] < 0:
                raise Stopped
    monkeypatch.setattr(inputs, "_u32", type("U", (), {
        "WindowFromPoint": lambda s, p: under,
        "GetAncestor": lambda s, h, kind: parents.get(h, h),
        "GetAsyncKeyState": lambda s, vk: 0x8000 if vk in held else 0,
    })())
    monkeypatch.setattr(inputs, "_ole_drag", lambda h: ole)
    front = iter(fronts)
    monkeypatch.setattr(inputs, "_foreground", lambda: next(front))
    monkeypatch.setattr(inputs, "sleep", sleep)
    monkeypatch.setattr(inputs, "move", lambda x, y, real=False: did.append("move"))
    monkeypatch.setattr(inputs, "mouse_down", lambda btn: did.append("down"))
    monkeypatch.setattr(inputs, "mouse_up", lambda btn: did.append("up"))
    def raw(*items):
        for it in items:
            sc = it.u.ki.wScan | (0x100 if it.u.ki.dwFlags & 0x0001 else 0)
            up = bool(it.u.ki.dwFlags & 0x0002)
            name = {0x01: "esc", 0x1D: "lctrl", 0x11D: "rctrl", 0x38: "lalt", 0x138: "ralt",
                    0x2A: "lshift", 0x36: "rshift"}.get(sc, hex(sc))
            did.append(name + (" up" if up else ""))
    monkeypatch.setattr(inputs, "_raw", raw)
    monkeypatch.setattr(inputs, "key_down", lambda k: pytest.fail("cleanup must use _raw, not key_down"))
    monkeypatch.setattr(inputs, "key_up", lambda k: pytest.fail("cleanup must use _raw, not key_up"))
    return did


def test_a_real_drag_that_is_stopped_is_cancelled_before_the_button_is_released(monkeypatch):
    did = _real(monkeypatch, 5)
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-3:] == ["esc", "esc up", "up"]
    did = _real(monkeypatch, None)
    inputs.drag([(0, 0), (400, 300)], real=True)
    assert "esc" not in did and did[-1] == "up"


def test_a_real_drag_releases_the_button_when_escape_fails(monkeypatch):
    """Even if raw Escape fails, esc up and mouse_up still run."""
    did = _real(monkeypatch, 5)

    def raw(*items):
        it = items[0]
        did.append((it.u.ki.wScan, bool(it.u.ki.dwFlags & 0x0002)))
        if not (it.u.ki.dwFlags & 0x0002):
            raise RuntimeError("raw failed")
    monkeypatch.setattr(inputs, "_raw", raw)
    with pytest.raises(RuntimeError, match="raw failed"):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-2:] == [(0x01, True), "up"]


def test_escape_never_goes_to_the_window_that_the_user_went_to(monkeypatch):
    did = _real(monkeypatch, 5, fronts=(1, 2))
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert "esc" not in did and did[-1] == "up"


def test_the_keys_of_the_kill_switch_are_let_go_before_escape(monkeypatch):
    """Ctrl+Alt+Q stops it, and the user still holds them (including right-side): Ctrl+Esc opens the Start menu."""
    did = _real(monkeypatch, 5, held=(0xA2, 0xA3, 0xA4))
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-6:] == ["lctrl up", "rctrl up", "lalt up", "esc", "esc up", "up"]


def test_real_drag_uses_root_window_under_start_point(monkeypatch):
    """Before mouse_down finishes activating the target, foreground can still be the old window."""
    did = _real(monkeypatch, 5, under=101, parents={101: 100, 102: 100, 200: 200}, fronts=(102,))
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-3:] == ["esc", "esc up", "up"]
    did = _real(monkeypatch, 5, under=101, parents={101: 100, 102: 100, 200: 200}, fronts=(200,))
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert "esc" not in did and did[-1] == "up"


def test_escape_drag_does_not_press_escape_without_ole_drag(monkeypatch):
    """On a slider or text selection, Escape could close a dialog of the user's."""
    did = _real(monkeypatch, 5, ole=False)
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert "esc" not in did and did[-1] == "up"


def test_watch_reverts_watched_when_thread_fails_to_start(monkeypatch):
    d = inputs._Drag(CARD, WIN, "left", 0x0202, 1, [True])

    class FailingThread:
        def __init__(self, **kw):
            pass

        def start(self):
            assert d.watched and d.held[0]
            raise RuntimeError("cannot start")
    monkeypatch.setattr(inputs.threading, "Thread", FailingThread)
    with pytest.raises(RuntimeError, match="cannot start"):
        d.watch()
    assert not d.watched and d.held[0]


def test_watch_keeps_held_true_when_watcher_cannot_attach(monkeypatch):
    import threading
    u = _app(monkeypatch)
    u.AttachThreadInput = lambda *a: 0
    u.IsWindow = lambda h: 0
    d = inputs._Drag(CARD, WIN, "left", 0x0202, 1, [True])
    d.watch()
    assert d.watched and d.held[0]
    for t in threading.enumerate():
        if t.name == "winhands-drag":
            t.join(1.0)


def test_button_held_refuses_when_user_holds_button_in_same_browser(monkeypatch):
    u = _app(monkeypatch)
    u.GetAsyncKeyState = lambda vk: 0x8000 if vk == 0x01 else 0
    monkeypatch.setattr(inputs, "_beside_front", lambda root, fg=None: True)
    monkeypatch.setattr(inputs.time, "sleep", lambda s: None)
    now = [0.0]
    monkeypatch.setattr(inputs.time, "monotonic", lambda: now.__setitem__(0, now[0] + 0.2) or now[0])
    with pytest.raises(inputs.UserInFront, match="holding the left mouse button"):
        with inputs._button_held(CARD, "left"):
            pytest.fail("entered drag while user held button")
    assert not u.attached and not u.held


def test_button_held_keeps_button_down_if_user_is_holding_it_at_exit(monkeypatch):
    u = _app(monkeypatch)
    user_down = [False]
    u.GetAsyncKeyState = lambda vk: 0x8000 if (vk == 0x01 and user_down[0]) else 0
    monkeypatch.setattr(inputs, "_beside_front", lambda root, fg=None: False)
    with inputs._button_held(CARD, "left"):
        assert u.held
        user_down[0] = True
    assert u.held and not u.attached


def test_a_stuck_app_keeps_the_button_down_until_its_drag_is_cancelled(monkeypatch):
    """The app starts Windows' own drag and stops answering: released then, it drops under the user's cursor."""
    u = _app(monkeypatch, ole_after=2)
    monkeypatch.setattr(inputs, "_cancel_ole", lambda ch, real=inputs._cancel_ole: u.back and real(ch))
    u.back = False
    with pytest.raises(inputs.InputNotDelivered, match="when the app is back"):
        inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.held and u.ole and not [m for m in u.sent if m[0] == 0x0202]
    u.back, end = True, time.monotonic() + 5
    while u.held and time.monotonic() < end:
        time.sleep(0.02)
    assert not u.held and not u.ole and "DROP" not in u.sent and u.sent[-1] == (0x0202, 990, 490)


def test_a_drop_that_closes_what_was_dragged_is_no_error(monkeypatch):
    u = _app(monkeypatch)
    u.SendMessageTimeoutA = lambda *a: int(0x0202 not in [m[0] for m in u.sent])
    u.IsWindow = lambda h: 0x0202 not in [m[0] for m in u.sent]
    inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.sent[-1] == (0x0202, 1700, 1000)


def test_a_long_drag_in_a_slow_app_is_no_error(monkeypatch):
    """Each move is taken, if slowly: only an app that takes none is stuck."""
    u, now = _app(monkeypatch), [0.0]
    monkeypatch.setattr(inputs.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(inputs.time, "sleep", lambda s: None)
    u.SendMessageTimeoutA = lambda *a: now.__setitem__(0, now[0] + 0.05) or 1
    assert inputs._drain(CARD, 500)


def test_a_drag_of_the_user_in_the_same_browser_is_left_alone(monkeypatch):
    u = _app(monkeypatch)
    u.ole = True
    with pytest.raises(inputs.InputNotDelivered, match="another drag"):
        inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert u.sent == [] and u.ole


def test_one_session_at_a_time_holds_the_button_of_a_thread(monkeypatch):
    u, turns = _app(monkeypatch), []

    @contextlib.contextmanager
    def turn(h, timeout=6.0):
        turns.append(h)
        yield
        assert not u.held
    monkeypatch.setattr(inputs, "_ui_turn", turn)
    inputs.vdrag([(1210, 710), (1700, 1000)], hwnd=WIN)
    assert turns == [WIN]


def _edit(monkeypatch, style, answers=True, limit=30000, text="", sel=(0, 0), truncate=None):
    sent, state = [], [text]

    class U:
        def GetWindowLongW(self, h, i):
            return style

        def SendMessageTimeoutW(self, h, msg, wp, lp, fl, ms, res):
            if not answers:
                return 0
            if msg == 0x00D5:
                if res is not None:
                    res._obj.value = limit
                return 1
            if msg == 0x000E:
                if res is not None:
                    res._obj.value = len(state[0].encode("utf-16-le")) // 2
                return 1
            if msg == 0x00B0:
                ctypes.cast(wp, ctypes.POINTER(ctypes.wintypes.DWORD))[0] = sel[0]
                ctypes.cast(lp, ctypes.POINTER(ctypes.wintypes.DWORD))[0] = sel[1]
                return 1
            if msg == 0x00B1:
                sent.append((msg, wp, lp))
                state[0] = "" if (wp, lp) == (0, -1) else state[0]
                return 1
            if msg == 0x00C2:
                val = ctypes.wstring_at(lp)
                sent.append((msg, val))
                if truncate is not None:
                    val = val[:truncate]
                elif limit:
                    val = val[:max(0, limit - len(state[0]))]
                state[0] = state[0] + val
                return 1
            sent.append((msg, wp, lp))
            return 1

        def __getattr__(self, name):
            return lambda *a: 1
    monkeypatch.setattr(inputs, "_u32", U())
    monkeypatch.setattr(inputs, "check", None)
    return sent


def test_text_goes_into_a_classic_edit_without_the_clipboard(monkeypatch):
    sent = _edit(monkeypatch, 4)
    inputs.edit_insert(5, "a\nb", replace=True)
    assert sent == [(0xB1, 0, -1), (0xC2, "a\r\nb")]


def test_multiline_text_goes_into_a_one_line_classic_edit(monkeypatch):
    sent = _edit(monkeypatch, 0)
    inputs.edit_insert(5, "a\nb", replace=True)
    assert sent == [(0xB1, 0, -1), (0xC2, "a\r\nb")]


def test_a_read_only_edit_is_not_written(monkeypatch):
    sent = _edit(monkeypatch, 0x0804)
    with pytest.raises(inputs.InputNotDelivered, match="nothing was written"):
        inputs.edit_insert(5, "a", replace=True)
    assert sent == []


def test_edit_insert_checks_limit_before_and_length_after(monkeypatch):
    sent = _edit(monkeypatch, 4, limit=5)
    with pytest.raises(inputs.InputNotDelivered, match="limit 5"):
        inputs.edit_insert(5, "123456", replace=True)
    assert sent == []

    sent = _edit(monkeypatch, 4, limit=5, text="abc", sel=(0, 0))
    with pytest.raises(inputs.InputNotDelivered, match="limit 5"):
        inputs.edit_insert(5, "def", replace=False)
    assert sent == []

    sent = _edit(monkeypatch, 4, limit=5, text="abcde", sel=(1, 4))
    inputs.edit_insert(5, "xyz", replace=False)
    assert sent == [(0xC2, "xyz")]

    _edit(monkeypatch, 4, limit=100, truncate=3)
    with pytest.raises(inputs.InputNotDelivered, match="kept 3 of 6"):
        inputs.edit_insert(5, "abcdef", replace=True)

    with pytest.raises(inputs.InputNotDelivered, match="NUL"):
        inputs.edit_insert(5, "ab\x00cd", replace=True)

    _edit(monkeypatch, 4, answers=False)
    with pytest.raises(inputs.InputNotDelivered, match="nothing was written"):
        inputs.edit_insert(5, "a", replace=False)


@pytest.mark.parametrize("cls, ok", [
    ("Edit", True), ("WindowsForms10.EDIT.app.0.1234", True), ("TEdit", True), ("TMemo", True),
    ("TSynEdit", False), ("CustomEdit", False), ("RICHEDIT50W", False),
])
def test_only_classic_edit_classes_use_edit_insert_and_control_chars(monkeypatch, cls, ok):
    sent = []
    u = _app(monkeypatch)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: WIN)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: CARD)
    monkeypatch.setattr(inputs, "_class_name", lambda h: cls)
    assert inputs.plain_edit_at(WIN) == (CARD if ok else 0)

    u.SendMessageTimeoutW = lambda h, msg, wp, lp, *a: sent.append((msg, wp)) or 1
    u.GetForegroundWindow = lambda: WIN
    u.GetWindowThreadProcessId = lambda h, p: 99
    monkeypatch.setattr(inputs, "_k32", type("K", (), {"GetCurrentThreadId": lambda s: 1})())
    monkeypatch.setattr(inputs, "_vk_of", lambda k: (0x56, 0x2F))
    inputs._vkey_at(WIN, "ctrl+v", 1, activate=False)
    assert ((0x0102, 0x16) in sent) is ok


def test_plain_edit_at_uses_focus_not_last_click_unless_point_given(monkeypatch):
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: WIN)
    monkeypatch.setattr(inputs, "_child_target", lambda h, x=None, y=None: 11 if (x, y) == (10, 10) else 22)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Edit")
    monkeypatch.setattr(inputs, "vpos", [(10, 10)])
    assert inputs.plain_edit_at(WIN) == 22
    assert inputs.plain_edit_at(WIN, (10, 10)) == 11

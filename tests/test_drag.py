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


def _real(monkeypatch, stop_at, held=(), fronts=(1, 1)):
    did, left = [], [stop_at]

    def sleep(s):
        if left[0] is not None:
            left[0] -= 1
            if left[0] < 0:
                raise Stopped
    monkeypatch.setattr(inputs, "_u32", type("U", (), {"WindowFromPoint": lambda s, p: 0,
                                                       "GetAsyncKeyState": lambda s, vk: 0x8000 if vk in held else 0})())
    front = iter(fronts)
    monkeypatch.setattr(inputs, "_foreground", lambda: next(front))
    monkeypatch.setattr(inputs, "sleep", sleep)
    monkeypatch.setattr(inputs, "move", lambda x, y, real=False: did.append("move"))
    monkeypatch.setattr(inputs, "mouse_down", lambda btn: did.append("down"))
    monkeypatch.setattr(inputs, "mouse_up", lambda btn: did.append("up"))
    monkeypatch.setattr(inputs, "key_down", lambda k: did.append(k))
    monkeypatch.setattr(inputs, "key_up", lambda k: did.append(k + " up"))
    return did


def test_a_real_drag_that_is_stopped_is_cancelled_before_the_button_is_released(monkeypatch):
    did = _real(monkeypatch, 5)
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-3:] == ["esc", "esc up", "up"]
    did = _real(monkeypatch, None)
    inputs.drag([(0, 0), (400, 300)], real=True)
    assert "esc" not in did and did[-1] == "up"


def test_a_real_drag_releases_the_button_when_escape_is_refused(monkeypatch):
    """The user took the front meanwhile: their window gets no Escape."""
    did = _real(monkeypatch, 5)

    def refuse(k):
        raise inputs.ForegroundBlocked("the user's window")
    monkeypatch.setattr(inputs, "key_down", refuse)
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-1] == "up"


def test_escape_never_goes_to_the_window_that_the_user_went_to(monkeypatch):
    did = _real(monkeypatch, 5, fronts=(1, 2))
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert "esc" not in did and did[-1] == "up"


def test_the_keys_of_the_kill_switch_are_let_go_before_escape(monkeypatch):
    """Ctrl+Alt+Q stops it, and the user still holds them: Ctrl+Esc opens the Start menu."""
    did = _real(monkeypatch, 5, held=(0x11, 0x12))
    with pytest.raises(Stopped):
        inputs.drag([(0, 0), (400, 300)], real=True)
    assert did[-5:] == ["ctrl up", "alt up", "esc", "esc up", "up"]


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


def _edit(monkeypatch, style, answers=True):
    sent = []

    class U:
        def GetWindowLongW(self, h, i):
            return style

        def SendMessageTimeoutW(self, h, msg, wp, lp, *a):
            sent.append((msg, ctypes.wstring_at(lp)) if msg == 0xC2 else (msg, wp, lp))
            return int(answers)

        def __getattr__(self, name):
            return lambda *a: 1
    monkeypatch.setattr(inputs, "_u32", U())
    monkeypatch.setattr(inputs, "check", None)
    return sent


def test_text_goes_into_a_classic_edit_without_the_clipboard(monkeypatch):
    sent = _edit(monkeypatch, 4)
    inputs.edit_insert(5, "a\nb", replace=True)
    assert sent == [(0xB1, 0, -1), (0xC2, "a\r\nb")]


@pytest.mark.parametrize("style, text", [(0x0804, "a"), (0, "a\nb")])
def test_a_read_only_or_one_line_edit_is_not_written(monkeypatch, style, text):
    sent = _edit(monkeypatch, style)
    with pytest.raises(inputs.InputNotDelivered, match="nothing was written"):
        inputs.edit_insert(5, text, replace=True)
    assert sent == []

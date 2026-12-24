"""Several sessions at work: a window parked off-screen, whoever parked it, is never "the user's window"."""
import ctypes
from types import SimpleNamespace

from winhands import uia

USER, MINE, OTHERS = 77, 9, 55  # the user's window, one this session parked, one another session parked
LEFT = {USER: 0, MINE: -16000, OTHERS: -23200}


def _guard(monkeypatch, front):
    gave, now = [], {"front": front}

    def rect(h, p):
        p._obj.left, p._obj.top, p._obj.right, p._obj.bottom = LEFT[h], 0, LEFT[h] + 1920, 1020
        return 1

    def to_front(h):
        gave.append(h)
        now["front"] = h
        return 1
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, IsWindow=lambda h: 1, IsWindowVisible=lambda h: 1, IsIconic=lambda h: 0,
        GetWindowRect=rect, GetForegroundWindow=lambda: now["front"], SetForegroundWindow=to_front,
        GetCursorPos=lambda p: 0, WindowFromPoint=lambda p: 0, SetWindowPos=lambda *a: 1))
    monkeypatch.setattr(uia, "_pid", lambda h: {USER: 100, MINE: 500, OTHERS: 600}[h])
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: 60.0)
    monkeypatch.setattr(uia.inputs, "consent", False)
    g = uia.FocusGuard(SimpleNamespace(ghosts={MINE: object()}, detached={}, win=None))
    g.thread, g._gil_held = SimpleNamespace(is_alive=lambda: True, ident=-1), True
    return g, gave, now


def test_a_window_parked_by_another_session_is_not_the_users(monkeypatch):
    g, gave, now = _guard(monkeypatch, front=OTHERS)
    assert not uia._user_window(OTHERS) and uia._user_window(USER)
    g.arm()
    assert g.user == 0
    g.check(MINE)  # nobody is looking: the front goes to no hidden window, so two sessions never fight over it
    assert gave == []


def test_the_front_is_not_given_back_to_a_window_that_was_parked_meanwhile(monkeypatch):
    g, gave, now = _guard(monkeypatch, front=OTHERS)
    g.user, g.until, g.hwnds = OTHERS, float("inf"), {MINE}
    g.check(MINE)
    assert gave == [] and g.user == 0


def test_the_users_own_window_still_gets_the_front_back(monkeypatch):
    g, gave, now = _guard(monkeypatch, front=USER)
    g.arm()
    assert g.user == USER
    for h in (MINE, OTHERS):  # this session's window, then one of another session
        now["front"] = h
        g.check(h)
        assert gave[-1] == USER and now["front"] == USER and g.user == USER

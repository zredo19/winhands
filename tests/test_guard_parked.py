"""Several sessions at work: a window parked off-screen, whoever parked it, is never "the user's window"."""
import ctypes
from types import SimpleNamespace

import winhands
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
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, IsWindow=lambda h: 1, IsWindowVisible=lambda h: 1, IsIconic=lambda h: 0,
        GetWindowRect=rect, GetForegroundWindow=lambda: now["front"], SetForegroundWindow=to_front,
        GetCursorPos=lambda p: 0, WindowFromPoint=lambda p: 0, SetWindowPos=lambda *a: 1))
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: {USER: 100, MINE: 500, OTHERS: 600}[h])
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: 60.0)
    monkeypatch.setattr(uia.inputs, "consent", False)
    g = winhands.focus.FocusGuard(SimpleNamespace(ghosts={MINE: object()}, detached={}, win=None))
    g.thread, g._gil_held = SimpleNamespace(is_alive=lambda: True, ident=-1), True
    return g, gave, now


def test_a_window_parked_by_another_session_is_not_the_users(monkeypatch):
    g, gave, now = _guard(monkeypatch, front=OTHERS)
    assert not winhands.parking._user_window(OTHERS) and winhands.parking._user_window(USER)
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


def _minimize(monkeypatch, *hwnds):
    away = set(hwnds)
    monkeypatch.setattr(winhands.winapi._u32, "IsIconic", lambda h: h in away)
    return away


def test_a_minimized_window_that_holds_the_front_is_not_the_users(monkeypatch):
    """A session minimized its idle window while it had the front: the next one took it for the user's."""
    g, gave, now = _guard(monkeypatch, front=USER)
    away = _minimize(monkeypatch, USER)
    g.arm()
    assert g.user == 0 and g._retry_t > 0  # it may be on its way up: look again
    g.check(USER)
    assert g.user == 0
    away.clear()  # the user did bring it up
    g.check(USER)
    assert g.user == USER


def test_the_front_is_not_given_back_to_a_window_minimized_meanwhile(monkeypatch):
    g, gave, now = _guard(monkeypatch, front=MINE)
    _minimize(monkeypatch, USER)
    g.user, g.hwnds = USER, {MINE}
    g.arm()  # its own window is in front when the step starts
    assert gave == [] and g.user == 0


def _with_bubble(monkeypatch, front):
    g, gave, now = _guard(monkeypatch, front)
    monkeypatch.setitem(LEFT, BUBBLE, -16000)
    monkeypatch.setattr(winhands.winapi._u32, "GetAncestor", lambda h, f: MINE if h == BUBBLE else h)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: {USER: 100, OTHERS: 600}.get(h, 500))
    return g, gave, now


BUBBLE = 91  # a browser bubble of this session's window


def test_the_front_goes_back_once_the_bubble_closes_and_only_once(monkeypatch):
    g, gave, now = _with_bubble(monkeypatch, front=OTHERS)
    g.arm()
    now["front"] = BUBBLE
    g.check(BUBBLE)
    assert gave == []  # open: Chromium closes a bubble that loses the front
    now["front"] = MINE
    g.check(MINE)  # closed: Windows activates its owner
    assert gave == [OTHERS]
    now["front"] = MINE
    g.check(MINE)  # not after a bubble: two sessions would fight over the front
    assert gave == [OTHERS]


def test_a_bubble_over_a_window_the_user_sees_gives_the_front_back_at_once(monkeypatch):
    g, gave, now = _with_bubble(monkeypatch, front=USER)
    g.arm()
    now["front"] = BUBBLE
    g.check(BUBBLE)
    assert gave == [USER] and g.user == USER


def test_the_guard_runs_from_the_first_step_with_nobody_in_front(monkeypatch):
    g, gave, now = _guard(monkeypatch, front=OTHERS)
    started = []
    monkeypatch.setattr(g, "watch", lambda: started.append(1))
    g.arm()
    assert g.user == 0 and started


def _open_bubble(monkeypatch, front=OTHERS):
    g, gave, now = _with_bubble(monkeypatch, front)
    clock = [100.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(winhands.winapi._u32, "GetShellWindow", lambda: DESKTOP, raising=False)
    g.arm()
    now["front"] = BUBBLE
    g.check(BUBBLE)
    return g, gave, now, clock


DESKTOP = 3


def test_a_bubble_does_not_hold_the_front_for_ever(monkeypatch):
    g, gave, now, clock = _open_bubble(monkeypatch)
    clock[0] += winhands.focus.LENT_MAX - 1
    g._check_lent(clock[0])
    assert gave == []
    clock[0] += 1
    g._check_lent(clock[0])
    assert gave == [OTHERS] and g._lent == 0


def test_the_front_goes_back_when_the_task_ends_with_the_bubble_open(monkeypatch):
    g, gave, now, clock = _open_bubble(monkeypatch)
    g.until = clock[0] + 1  # done()
    clock[0] += 2
    g._check_lent(clock[0])
    assert gave == [OTHERS] and g._lent == 0


def test_a_failed_return_of_the_front_is_tried_again(monkeypatch):
    g, gave, now, clock = _open_bubble(monkeypatch)
    tries = []
    monkeypatch.setattr(winhands.focus, "_give_foreground", lambda h: tries.append(h) or len(tries) > 1)
    now["front"] = MINE
    g.check(MINE)  # closed, and Windows refuses
    assert tries == [OTHERS] and g._lent == OTHERS
    clock[0] += 1
    g._check_lent(clock[0])
    assert tries == [OTHERS, OTHERS] and g._lent == 0


def test_the_front_goes_to_the_desktop_when_its_window_is_gone(monkeypatch):
    g, gave, now, clock = _open_bubble(monkeypatch)
    monkeypatch.setattr(winhands.winapi._u32, "IsWindow", lambda h: h != OTHERS)
    now["front"] = MINE
    g.check(MINE)
    assert gave == [DESKTOP] and g._lent == 0


def test_a_late_return_never_moves_the_front_the_user_took(monkeypatch):
    g, gave, now, clock = _open_bubble(monkeypatch)
    now["front"] = USER
    clock[0] += winhands.focus.LENT_MAX + 1
    g._check_lent(clock[0])
    assert gave == [] and g._lent == 0


def test_a_failed_return_waits_before_the_next_try_also_after_the_task(monkeypatch):
    g, gave, now, clock = _open_bubble(monkeypatch)
    tries = []
    monkeypatch.setattr(winhands.focus, "_give_foreground", lambda h: tries.append(h) and False)
    g.until = clock[0] + 1
    clock[0] += 2
    for _ in range(20):  # the loop looks every 50 ms
        g._check_lent(clock[0])
        clock[0] += 0.05
    assert len(tries) == 2

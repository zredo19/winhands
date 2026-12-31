"""Windows may refuse simulated input (error 5: a desktop that is not the one in use, such as a locked PC). The step runs
all the same, and done() puts every window back."""
from types import SimpleNamespace

import pytest

import winhands
from winhands import inputs, server, uia, watchdog

USER, DRIVEN = 77, 5


def refuse(*events):
    raise PermissionError(13, "Acceso denegado", None, 5)


@pytest.fixture
def guard(monkeypatch):
    """A driven window holds the front and Windows does not let the user's one come back."""
    monkeypatch.setattr(inputs, "_raw", refuse)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: DRIVEN, GetAncestor=lambda h, f: h, IsWindow=lambda h: 1, IsIconic=lambda h: 0,
        SetForegroundWindow=lambda h: 0, GetWindowThreadProcessId=lambda h, p: 0, GetWindowRect=lambda h, r: 0))
    g = winhands.focus.FocusGuard(SimpleNamespace(ghosts={DRIVEN: object()}, detached={}, win=None))
    g.hk_vk, g.user = 0x87, USER
    g.thread = SimpleNamespace(is_alive=lambda: True, ident=-1)  # no hook thread here
    yield g
    g.disarm()


def test_a_refused_key_does_not_stop_the_guard(guard):
    guard.arm()
    assert "give back FAILED" in guard.trace[-1][2]


def test_a_refused_key_does_not_stop_the_step_nor_its_done(guard, monkeypatch):
    released = []
    d = SimpleNamespace(detached={}, ghosts={DRIVEN: 1}, _awake_bg=set(), mark=lambda: None, after_action=lambda: "after",
                        unlock_windows=lambda clear_claims=False: None, route_note=lambda t0: "",
                        release_ghosts=lambda: released.append(1), last_ghost_use=0)
    monkeypatch.setattr(server, "FOCUS", guard)
    monkeypatch.setattr(server, "HOOKS", SimpleNamespace(start=lambda **k: None, stop=lambda: None))
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None, "overlay": None, "killed": False, "user": False,
                                          "ns": {"done": lambda: server.state.update(done=True)}})
    text = server._exec("print('ran'); done()", False)[0]
    assert "ran" in text and "ERROR" not in text and released == [1]


@pytest.fixture
def desk(monkeypatch):
    """Three parked windows: 1 minimized before, 2 and 3 covered."""
    d = uia.Desk.__new__(uia.Desk)
    d.ghosts, d._awake_bg = {1: "wp1", 2: "wp2", 3: "wp3"}, set()
    d._occluded_ghosts, d._occluded_rects, d._occluded_above = {2, 3}, {2: "r2", 3: "r3"}, {2: {77}, 3: {77}}
    s = SimpleNamespace(back=[], bad={2}, stopped=[])
    d.parker = SimpleNamespace(stop=lambda: s.stopped.append(1), start=lambda: None)
    d.last_ghost_use = 0.0
    monkeypatch.setattr(inputs, "release_page_focus", lambda **k: None)

    def unghost(h, minimize=True):  # like the real one: it forgets the window before moving it
        d.ghosts.pop(h)
        d._occluded_ghosts.discard(h)
        d._occluded_rects.pop(h, None)
        d._occluded_above.pop(h, None)
        if h in s.bad:
            refuse()
        s.back.append((h, minimize))
    d.unghost = unghost
    return d, s


@pytest.mark.parametrize("bad", [{1}, {2}, {3}, {1, 2}])
def test_the_windows_that_fail_do_not_leave_the_others_away(desk, bad):
    d, s = desk
    s.bad = bad
    assert d.release_ghosts() == sorted(bad)
    assert s.back == [(h, True) for h in (1, 2, 3) if h not in bad]


def test_the_window_that_failed_is_kept_to_try_again(desk):
    d, s = desk
    d.release_ghosts()
    assert d.ghosts == {2: "wp2"} and d._occluded_ghosts == {2} and d._occluded_rects == {2: "r2"} and d._occluded_above == {2: {77}}
    assert s.stopped == []  # its dialogs are still watched
    s.bad.clear()
    assert d.release_ghosts() == [] and s.back[-1] == (2, True) and d.ghosts == {} and s.stopped == [1]


def test_a_failure_before_the_windows_does_not_leave_them_away(desk, monkeypatch):
    d, s = desk
    s.bad.clear()
    monkeypatch.setattr(inputs, "release_page_focus", lambda **k: refuse())
    assert d.release_ghosts() == [] and [h for h, _ in s.back] == [1, 2, 3]


def test_done_says_which_window_is_still_away(monkeypatch):
    d = SimpleNamespace(detached={}, ghosts={2: 1}, _awake_bg=set(), mark=lambda: None, after_action=lambda: "after",
                        unlock_windows=lambda clear_claims=False: None, route_note=lambda t0: "", release_ghosts=lambda: [2],
                        last_ghost_use=0)
    monkeypatch.setattr(server, "FOCUS", SimpleNamespace(arm=lambda: None, disarm=lambda *a, **k: None))
    monkeypatch.setattr(server, "HOOKS", SimpleNamespace(start=lambda **k: None, stop=lambda: None))
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    woken = []
    monkeypatch.setattr(server, "_ghost_wake", SimpleNamespace(set=lambda: woken.append(1)))
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None, "overlay": None, "killed": False, "user": False,
                                          "ns": {"done": lambda: server.state.update(done=True)}})
    text = server._exec("done()", False)[0]
    assert "hwnd=2" in text and "could not be put back yet" in text and woken == [1]


def test_a_window_still_away_keeps_its_dialogs_off_screen_and_is_tried_again_later(desk, monkeypatch):
    d, s = desk
    now = [100.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    d.parker.start = lambda: s.stopped.append("start")
    d.last_ghost_use, s.bad = 0.0, {3}  # the last one: unghost() has already stopped the watch when it fails
    d.release_ghosts()
    assert s.stopped[-1] == "start" and d.release_idle(30) is False  # not again and again
    now[0], s.bad = 131.0, set()
    assert d.release_idle(30) is True and d.ghosts == {}


def test_a_window_that_could_not_go_back_is_still_in_the_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    book = winhands.parking.GhostBook()
    wp = winhands.winapi._WP(showCmd=1)
    book[9] = wp
    book.pop(9)
    book.setdefault(9, wp)
    assert winhands.parking._ghost_file().exists() and book.setdefault(9, None) is wp


def test_done_closes_the_windows_of_open_url_also_after_the_headless_browser(guard, monkeypatch):
    calls = []
    d = SimpleNamespace(detached={}, ghosts={}, _awake_bg=set(), mark=lambda: None, after_action=lambda: "after", done_flag=True,
                        unlock_windows=lambda clear_claims=False: None, route_note=lambda t0: "", last_ghost_use=0,
                        close_openers=lambda: calls.append("close"), release_ghosts=lambda: calls.append("release"))
    c = SimpleNamespace(active=False, acted=False, confirmed=False, after_action=lambda: "tab", done=lambda: None)
    monkeypatch.setattr(server, "FOCUS", guard)
    monkeypatch.setattr(server, "HOOKS", SimpleNamespace(start=lambda **k: None, stop=lambda: None))
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": c, "overlay": None, "killed": False, "user": False,
        "ns": {"done": lambda: (server.state.update(done=True), setattr(c, "acted", True))}})
    assert "tab" in server._exec("done()", False)[0]
    assert calls == ["close", "release"] and d.done_flag is False


def test_bubbles_go_back_after_their_window(monkeypatch):
    """While it is still off-screen the watchdog sends them away again."""
    d, log = uia.Desk.__new__(uia.Desk), []
    d.ghosts, d._ghost_lock = {9: winhands.winapi._WP(showCmd=2)}, uia.threading.RLock()
    d._unpark = lambda h: log.append("bubbles")
    d._other_session = lambda h: None
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, GetForegroundWindow=lambda: 77,
                                                     SetWindowPlacement=lambda h, p: log.append("window")))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    d.unghost(9, minimize=False)
    assert log == ["window", "bubbles"]


def test_bubbles_stay_with_a_window_that_another_session_uses(monkeypatch):
    d, props, moved = uia.Desk.__new__(uia.Desk), {}, []
    d.ghosts, d._ghost_lock, d._park_lock = {9: winhands.winapi._WP(showCmd=2)}, uia.threading.RLock(), uia.threading.Lock()
    d.parked, d._other_session = {40: (9, 100, 50)}, lambda h: 222
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, SetWindowPos=lambda *a: moved.append(a)))
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(GetPropW=lambda h, n: 0, SetPropW=lambda h, n, v: props.update({h: v})))
    d.unghost(9)
    assert moved == [] and d.parked == {} and watchdog.unpack(props[40]) == (100, 50)  # the last one puts it back


def test_a_maximized_window_parked_by_another_session_comes_back_whole(monkeypatch):
    d, slots = uia.Desk.__new__(uia.Desk), []
    d.ghosts, d._ghost_lock = {9: winhands.winapi._WP(showCmd=3)}, uia.threading.RLock()
    d._unpark, d._other_session = (lambda h: None), (lambda h: None)
    monkeypatch.setattr(winhands.winapi, "_screen_area", lambda r: (0, 0, 1920, 1040))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [77, 9])
    monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda *a: slots.append(a))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, GetForegroundWindow=lambda: 77,
                        GetSystemMetrics=lambda i: 4, SetWindowPlacement=lambda h, p: 1))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    d.unghost(9)
    assert slots[-1][2:6] == (-8, -8, 1936, 1056)

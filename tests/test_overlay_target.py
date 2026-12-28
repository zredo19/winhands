"""The overlay (border, "is working" pill, cursor) shows on the window and the tab winhands works in, and stays there."""
from types import SimpleNamespace

import pytest

from winhands import server
from winhands.tabwatch import TabWatch


class _Ov:
    def __init__(self):
        self.calls, self.active, self.locate = [], True, None

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, *a))

    def shown(self):
        return [c[1] for c in self.calls if c[0] == "show"]


@pytest.fixture
def ov(monkeypatch):
    o = _Ov()
    monkeypatch.setattr(server, "state", {**server.state, "overlay": o, "overlay_off": False, "cdp": None,
                                          "cursor_hwnd": 0, "target_old": False, "done": False, "acting": True})
    monkeypatch.setattr(server, "_popup_owner", lambda h: {91: 9}.get(h, 0))
    monkeypatch.setattr(server, "_is_browser", lambda h: False)
    monkeypatch.setattr(server.inputs, "virtual", True)
    monkeypatch.setattr(server.inputs, "consent", False)
    monkeypatch.setattr(server.inputs, "last_v_hwnd", [0])
    monkeypatch.setattr(server._u32, "IsWindow", lambda h: 1)
    return o


def _desk(**kw):
    d = SimpleNamespace(win=None, _win_hwnd=0, ghosts={}, detached={}, confirmed=False, mark=lambda: None, release_ghosts=lambda: 0,
                        after_action=lambda: "", unlock_windows=lambda **k: None, **kw)
    for name in server.DESK_HELPERS:
        d.__dict__.setdefault(name, lambda *a, **k: None)
    return d


def _run(monkeypatch, d, code):
    monkeypatch.setattr(server.HOOKS, "start", lambda **k: None)
    monkeypatch.setattr(server.HOOKS, "stop", lambda: None)
    monkeypatch.setattr(server.FOCUS, "arm", lambda *a, **k: None)
    monkeypatch.setattr(server.FOCUS, "disarm", lambda *a, **k: None)
    server.state.update(desk=d, ns={"use": lambda h: server._target_used(h), "done": lambda: server.state.update(done=True)})
    return server._exec(code, False)


def test_a_new_task_never_shows_on_the_window_of_the_last_one(monkeypatch, ov):
    d = _desk()
    d._win_hwnd = 5
    _run(monkeypatch, d, "use(5); done()")
    ov.calls.clear()
    _run(monkeypatch, d, "use(9)")
    assert ov.shown() == [9] and server.state["cursor_hwnd"] == 9
    d._win_hwnd = 9
    ov.calls.clear()
    _run(monkeypatch, d, "pass")                    # the same task goes on: it is there from the first moment
    assert ov.shown() == [9]


def test_after_a_long_silence_it_waits_for_the_first_window_used(monkeypatch, ov):
    d = _desk()
    d._win_hwnd = 5
    server.state["run_end"] = server.time.monotonic() - server.LINGER - 1
    _run(monkeypatch, d, "pass")
    assert ov.shown() == []


def test_it_follows_the_window_of_the_click_and_a_menu_counts_as_its_window(monkeypatch, ov):
    server.state["desk"] = _desk()
    server.state["desk"]._win_hwnd = 5
    server.inputs.last_v_hwnd[0] = 91
    server._cursor_move(ov, 10, 10)
    names = [c[0] for c in ov.calls]
    assert ov.shown() == [9] and names.index("show") < names.index("point")
    monkeypatch.setattr(server.inputs, "consent", True)     # real input: the window of an old click means nothing
    server._cursor_move(ov, 10, 10)
    assert ov.shown() == [9, 5]


def test_the_target_was_closed_and_the_window_in_front_is_the_users(monkeypatch, ov):
    d = _desk(_target_lost=lambda: True)
    d._win_hwnd = 5
    d.after_action = lambda: setattr(d, "_win_hwnd", 77) or ""      # what observe() answers: the user's window
    _run(monkeypatch, d, "use(5)")
    assert ov.calls[-1] == ("hide", 0) and server.state["cursor_hwnd"] == 0
    ov.calls.clear()
    _run(monkeypatch, d, "pass")
    assert ov.shown() == []


def test_it_moves_to_the_dialog_the_last_step_opened(monkeypatch, ov):
    d = _desk()
    d._win_hwnd = 5
    d.after_action = lambda: setattr(d, "_win_hwnd", 6) or ""
    _run(monkeypatch, d, "use(5)")
    assert server.state["cursor_hwnd"] == 6 and ov.locate() == 6


def test_a_parked_window_the_user_brought_back_shows_it(monkeypatch, ov):
    d = _desk(_seen=lambda h: h == 8)
    d.ghosts = {7: 1, 8: 1}
    server.state["desk"] = d
    assert server._window_visible_gate(8) is True and server._window_visible_gate(7) is False


def _watch(**kw):
    w = SimpleNamespace(title="A", front=0, idle=60.0, working=False, tab="a", reads=0)

    def tab_of(h):
        w.reads += 1
        return w.tab
    t = TabWatch(lambda h: w.title, lambda: w.front, lambda: w.idle, lambda: w.working, lambda: True, tab_of=tab_of)
    t._thread = object()  # no thread: the test takes the steps
    t.mark(9)
    t.step(0.0)
    return w, t


def test_it_hides_on_another_tab_of_the_same_window_and_comes_back():
    w, t = _watch()
    assert t.shown(9)
    w.title, w.tab, w.front, w.idle = "B", "b", 9, 0.0
    assert t.step(1.0) is True and not t.shown(9) and t.shown(8)
    w.idle, w.working = 30.0, True                         # they go on reading that tab while winhands works
    t.step(5.0)
    assert not t.shown(9)
    w.title, w.tab = "A", "a"
    assert t.step(6.0) is True and t.shown(9)


def test_a_new_title_of_the_same_tab_and_a_tab_winhands_opened_keep_it():
    w, t = _watch()
    w.title = "(1) A"
    assert t.step(1.0) is False and t.shown(9)
    w.title, w.tab, w.working = "New tab", "n", True       # key('ctrl+t')
    t.step(2.0)
    assert t.shown(9) and t.key == "n"
    w.title, w.tab = "?", None                             # it did not answer
    t.step(3.0)
    assert t.shown(9)


def test_tabs_with_the_same_title_are_told_apart_only_in_the_window_in_front():
    w, t = _watch()
    w.tab, w.idle, before = "b", 0.0, w.reads
    t.step(9.0)
    assert w.reads == before                               # nobody looks at it: no work for the browser
    w.front = 9
    assert t.step(10.0) is True and not t.shown(9)


def test_acting_again_makes_the_tab_in_view_the_one_of_the_work():
    w, t = _watch()
    w.title, w.tab, w.front, w.idle = "B", "b", 9, 0.0
    t.step(1.0)
    t.mark(9)
    assert t.shown(9)
    t.step(2.0)
    assert t.shown(9) and t.key == "b"


def test_a_long_drag_does_not_read_the_tabs_at_every_step():
    w, t = _watch()
    w.reads = 0
    for i in range(50):
        t.mark(9)
        t.step(0.01 * i)
    assert w.reads == 0
    t.step(2.0)
    assert w.reads == 1 and t.shown(9)


def test_the_badge_is_drawn_beforehand_once_when_the_first_task_starts(monkeypatch):
    from winhands import overlay
    ov, posted = overlay.Overlay.__new__(overlay.Overlay), []
    ov.warmed, ov._post = False, lambda m, *a: posted.append(m)
    monkeypatch.setattr(server, "state", {**server.state, "overlay": ov, "overlay_off": False, "overlay_quiet": False})
    server._overlay_warm()
    server._overlay_warm()
    assert posted == [overlay.WM_APP + 5]
    ov.cursor_only, ov.scale, ov.text, ov._st, ov._prov, ov.cache = False, 1.0, None, "acting", "claude", {}
    ov._warm()
    ready = dict(ov.cache)
    ov._dot_sprites(1.0, "acting", ov._banner_base(1.0, False)[1][2])
    assert len(ready) == 2 and ov.cache == ready

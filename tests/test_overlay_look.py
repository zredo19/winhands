"""A window that winhands only looked at, and that the user has in front, does not keep the border between steps."""
from test_overlay_target import _desk, _run, ov  # noqa: F401

from winhands import server


def _front(monkeypatch, h):
    monkeypatch.setattr(server._u32, "GetForegroundWindow", lambda: h)


def test_a_look_at_the_window_in_front_does_not_leave_the_border_there(monkeypatch, ov):
    _front(monkeypatch, 5)
    d = _desk(acted=False)
    d._win_hwnd = 5
    _run(monkeypatch, d, "use(5)")
    assert ov.calls[-1] == ("hide", server.LOOKED)
    ov.calls.clear()
    _run(monkeypatch, d, "pass")                    # the next step says nothing about that window
    assert ov.shown() == []


def test_the_observe_tool_does_not_leave_it_either(monkeypatch, ov):
    _front(monkeypatch, 5)
    server.state.update(desk=_desk(acted=True), cursor_hwnd=5)      # acted: of an older run, on another window
    server._overlay_end(ov, False, False)
    assert ov.calls[-1] == ("hide", server.LOOKED)


def test_a_window_where_it_acted_keeps_the_border_while_the_user_watches(monkeypatch, ov):
    _front(monkeypatch, 5)
    d = _desk(acted=True)
    d._win_hwnd = 5
    _run(monkeypatch, d, "use(5)")
    assert ov.calls[-1] == ("hide", server.LINGER)
    d.acted = False
    _run(monkeypatch, d, "use(5)")                  # a step that only reads, of the same task
    assert ov.calls[-1] == ("hide", server.LINGER)
    _run(monkeypatch, d, "use(5); done()")
    _run(monkeypatch, d, "use(5)")                  # another task
    assert ov.calls[-1] == ("hide", server.LOOKED)


def test_a_window_behind_keeps_it(monkeypatch, ov):
    _front(monkeypatch, 77)
    d = _desk(acted=False)
    d._win_hwnd = 5
    _run(monkeypatch, d, "use(5)")
    assert ov.calls[-1] == ("hide", server.LINGER)

"""The watchdog process keeps the bubbles of parked browsers off the user's screen while the server is busy."""
import ctypes
import threading
from types import SimpleNamespace

import winhands
from winhands import uia, watchdog

BROWSER, BUBBLE, CHILD, NOTEPAD = 5, 6, 7, 8


def _desktop(browser_x=-16000, bubble=(-1920, 90, -1502, 188)):
    """A browser and its bubble; bubble is where Chromium shows it (the left monitor starts at -1920)."""
    rects = {BROWSER: (browser_x, 0, browser_x + 1920, 1020), BUBBLE: bubble, CHILD: bubble, NOTEPAD: (0, 0, 800, 600)}
    names = {BROWSER: "Chrome_WidgetWin_1", BUBBLE: "Chrome_WidgetWin_1", CHILD: "Chrome_WidgetWin_1", NOTEPAD: "Notepad"}
    moves, props = [], {}

    def fill(rect, values):
        rect.left, rect.top, rect.right, rect.bottom = values

    def class_name(h, buf, n):
        buf.value = names[h]
        return len(names[h])

    def rect_of(h, p):
        fill(p._obj, rects[h])
        return 1

    def monitor(m, p):
        fill(p._obj.rcWork, (-1920, 0, 0, 1040))
        return 1

    def move(h, after, x, y, w, hgt, flags):
        l, t, r, b = rects[h]
        rects[h] = (x, y, x + r - l, y + b - t)
        moves.append((h, x, y))
        return 1

    def pid_of(h, p):
        p._obj.value = 500
        return 1
    u = SimpleNamespace(
        GetClassNameW=class_name, GetWindowRect=rect_of, GetWindowThreadProcessId=pid_of, SetWindowPos=move,
        GetAncestor=lambda h, f: (BROWSER if h == CHILD else h) if f == 2 else {BUBBLE: BROWSER, CHILD: BROWSER}.get(h, h),
        MonitorFromRect=lambda p, f: 1, GetMonitorInfoW=monitor, SetPropW=lambda h, n, v: props.__setitem__((h, n), v))
    return watchdog.PopupKeeper(u), rects, moves, props


def test_a_bubble_of_a_parked_browser_goes_over_its_window():
    k, rects, moves, props = _desktop()
    pids = []
    k.on_browser = pids.append
    assert k.seen(BUBBLE) and moves == [(BUBBLE, -16000, 90)]            # same place inside its window
    assert watchdog.unpack(props[BUBBLE, watchdog.FROM]) == (-1920, 90)  # where it was, to put it back
    assert not k.seen(BUBBLE) and len(moves) == 1                        # already off-screen: its own move is no news
    rects[BUBBLE] = (-1920, 90, -1502, 188)                              # Chromium lays it out again
    assert k.seen(BUBBLE) and len(moves) == 2 and pids == [500]          # the moves of that browser are followed once


def test_only_popups_of_parked_browsers_are_touched():
    for x in (0, -1920, -3804, -32000):  # on a monitor, a sliver beside it, minimized
        k, _, moves, _ = _desktop(browser_x=x)
        assert not k.seen(BUBBLE) and moves == []
    k, _, moves, _ = _desktop()
    assert not k.seen(BROWSER) and not k.seen(CHILD) and not k.seen(NOTEPAD) and moves == []


def test_the_keeper_does_not_fight_an_app_that_insists():
    k, rects, moves, _ = _desktop()
    for _ in range(30):
        rects[BUBBLE] = (-1920, 90, -1502, 188)
        k.seen(BUBBLE)
    assert len(moves) == 12


def test_saved_positions_survive_the_round_trip():
    for at in ((-1920, 90), (0, 0), (1919, -1080), (-25600, 5)):
        assert watchdog.unpack(watchdog.pack(*at)) == at
    assert watchdog.unpack(None) is None and watchdog.unpack(0) is None


def test_a_bubble_moved_by_the_watchdog_comes_back_with_its_window(monkeypatch):
    placed, removed = [], []
    monkeypatch.setattr(winhands.winapi, "_owned", lambda owner: [BUBBLE, CHILD])
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(
        GetPropW=lambda h, n: watchdog.pack(-1920, 90) if h == BUBBLE else None,
        RemovePropW=lambda h, n: removed.append(h)))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, SetWindowPos=lambda h, a, x, y, *r: placed.append((h, x, y))))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    d = object.__new__(uia.Desk)
    d.parked, d._park_lock = {}, threading.Lock()
    d._unpark(BROWSER)
    assert placed == [(BUBBLE, -1920, 90)] and removed == [BUBBLE]

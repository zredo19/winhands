"""The formula bar of Power Apps Studio: a code editor whose accessible field is a 2 px strip, 1 px below the top of
its bar. Measured in the real app: one edit lost 3.5 s in scrolls that moved nothing and 0.9 s in a click that missed."""
from types import SimpleNamespace

import pytest

from winhands import uia

BAR, STRIP = (0, 259, 1000, 340), (90, 260, 1400, 262)


class Clock:
    def __init__(self, monkeypatch):
        self.t = 100.0
        monkeypatch.setattr(uia.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(uia.time, "sleep", lambda s: setattr(self, "t", self.t + s))


@pytest.fixture
def desk(monkeypatch):
    d = object.__new__(uia.Desk)
    d.clock, d.clicks, d.scrolls = Clock(monkeypatch), [], []
    d.stop = lambda: None
    d.focused = lambda: False
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **k: d.clicks.append((x, y)))
    monkeypatch.setattr(uia, "_class_name", lambda h: "Other")
    rec = d.rec = {"hwnd": 9, "role": "edit", "name": "Power Fx", "rect": STRIP, "clip_y": (259, 340), "scrollable": True,
                   "win_origin": (0, 0), "el": None}
    d.flat = {9: [rec]}
    d._live = lambda r: {"rect": r["rect"], "win_origin": (0, 0)}

    def wait(what):
        def call(*a, waitTime=0.5):
            d.scrolls.append(what)
            d.clock.t += waitTime
        return call
    d.pattern = SimpleNamespace(ScrollIntoView=wait("item"), Scroll=wait("step"), VerticallyScrollable=True)
    monkeypatch.setattr(uia, "_get_pattern", lambda c, name: d.pattern)

    class Ctl:
        HasKeyboardFocus = property(lambda self: d.focused())
    d._ctl = lambda r: Ctl()
    return d


def live(d):
    return d._live(d.rec)


def test_a_two_pixel_strip_inside_its_bar_is_not_out_of_view(desk):
    assert desk._scroll_if_clipped(desk.rec, live(desk), 261) == live(desk)
    assert desk.scrolls == [] and desk.clock.t == 100.0


@pytest.mark.parametrize("rect", [(90, 255, 1400, 257), (90, 341, 1400, 343)])
def test_a_strip_outside_its_bar_is_scrolled(desk, rect):
    desk.rec["rect"] = rect
    desk._scroll_if_clipped(desk.rec, live(desk), (rect[1] + rect[3]) // 2)
    assert "item" in desk.scrolls


def test_a_tall_field_at_the_edge_of_the_view_is_still_scrolled(desk):
    desk.rec["rect"] = (90, 200, 1400, 322)                  # its middle is 2 px below the top edge
    desk._scroll_if_clipped(desk.rec, live(desk), 261)
    assert "item" in desk.scrolls


def test_the_first_click_goes_to_the_text_below_a_strip_that_is_wholly_in_view(desk):
    desk.focused = lambda: (745, 274) in desk.clicks
    assert desk._focus_edit(desk.rec, live(desk), 9)
    assert desk.clicks == [(745, 274)] and desk.scrolls == []
    assert desk.clock.t - 100 < 0.3


@pytest.mark.parametrize("clip", [(260, 340), (200, 262), (200, 270), None])
def test_a_strip_that_may_be_a_field_almost_out_of_view_gets_its_middle_clicked_first(desk, clip):
    desk.rec["clip_y"] = clip
    desk._viewport_y = lambda r, l: None                      # only the click matters here
    desk.focused = lambda: bool(desk.clicks)
    desk._focus_edit(desk.rec, live(desk), 9)
    assert desk.clicks == [(745, 261)]


def test_a_control_below_the_strip_is_never_pressed(desk):
    desk.flat[9].append({"role": "button", "rect": (0, 264, 1500, 300)})
    desk.focused = lambda: bool(desk.clicks)
    desk._focus_edit(desk.rec, live(desk), 9)
    assert desk.clicks == [(745, 261)]


def test_a_scroll_ends_as_soon_as_the_element_stops_moving(desk):
    tops, start = [500, 470, 420, 300], desk.clock.t         # it glides for a moment: the last place counts

    def rect():
        if not desk.scrolls:
            return (90, 500, 1400, 540)
        y = tops[min(int((desk.clock.t - start) / 0.03), 3)]
        return (90, y, 1400, y + 40)

    class El:
        CurrentBoundingRectangle = property(
            lambda self: SimpleNamespace(**dict(zip(("left", "top", "right", "bottom"), rect()))))
    desk.rec.update(rect=(90, 500, 1400, 540), clip_y=(200, 400), el=El())
    desk._live = lambda r: {"rect": rect(), "win_origin": (0, 0)}
    out = desk._scroll_if_clipped(desk.rec, {"rect": rect(), "win_origin": (0, 0)}, 520)
    assert out["rect"][1] == 300 and desk.scrolls == ["item"]
    assert desk.clock.t - 100 < 0.35


def test_scrolling_stops_when_nothing_moves(desk):
    desk.rec.update(rect=(90, 500, 1400, 540), clip_y=(200, 400))
    desk._scroll_if_clipped(desk.rec, live(desk), 520)
    assert desk.scrolls.count("step") == 2 and desk.clock.t - 100 < 2

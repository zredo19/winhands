"""The formula bar of Power Apps Studio: a code editor whose accessible field is a 2 px strip, 1 px below the top of
its bar. Measured in the real app: one edit lost 3.5 s in scrolls that moved nothing and 0.9 s in a click that missed."""
from types import SimpleNamespace

import pytest

import winhands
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
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Other")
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
    monkeypatch.setattr(winhands.common, "_get_pattern", lambda c, name: d.pattern)

    d.handles = {}                                            # level of a container -> its window
    d.boxes = [(90, 260, 1400, 305), BAR, (0, 0, 1500, 900)]  # the live containers around the strip, inside out
    d.cls = "inputarea monaco-mouse-cursor-text"              # as Chrome gives it for the real Monaco

    class Ctl:
        HasKeyboardFocus = property(lambda self: d.focused())
        ClassName = property(lambda self: d.cls)
        NativeWindowHandle = property(lambda self: d.handles.get(self.level, 0))

        def __init__(self, level=-1):
            self.level = level

        def GetParentControl(self):
            return Ctl(self.level + 1) if self.level + 1 < len(d.boxes) else None

        @property
        def BoundingRectangle(self):
            return SimpleNamespace(**dict(zip(("left", "top", "right", "bottom"), d.boxes[self.level])))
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
    assert desk.clock.t - 100 < 0.5


def test_scrolling_stops_at_the_end_of_the_container(desk):
    desk.pattern.VerticalScrollPercent = 100.0
    desk.rec.update(rect=(90, 500, 1400, 540), clip_y=(200, 400))
    desk._scroll_if_clipped(desk.rec, live(desk), 520)
    assert desk.scrolls.count("step") == 2 and desk.clock.t - 100 < 2


@pytest.mark.parametrize("role, seen, now", [
    ("button", (90, 399, 300, 400), (90, 399, 300, 400)),     # a sliver on the edge of the list
    ("button", (90, 393, 300, 400), (90, 393, 300, 400)),
    ("edit", (90, 399, 1400, 400), (90, 399, 1400, 400)),
    ("edit", (90, 300, 1400, 340), (90, 398, 1400, 400)),     # a tall field that left the view after the snapshot
])
def test_a_sliver_of_a_clipped_control_is_still_scrolled_in(desk, role, seen, now):
    desk.rec.update(role=role, rect=seen, clip_y=(200, 400))
    desk._live = lambda r: {"rect": now, "win_origin": (0, 0)}
    desk._scroll_if_clipped(desk.rec, live(desk), (now[1] + now[3]) // 2 + 1)
    assert "item" in desk.scrolls


def test_steps_go_on_while_the_container_moves_and_the_clipped_rect_does_not(desk):
    desk.rec.update(role="button", rect=(90, 399, 300, 400), clip_y=(200, 400))

    def step(*a, waitTime=0.5):
        desk.scrolls.append("step")
        desk.pattern.VerticalScrollPercent += 5.0
    desk.pattern.VerticalScrollPercent, desk.pattern.Scroll = 0.0, step
    desk._live = lambda r: {"rect": (90, 300, 300, 330) if desk.scrolls.count("step") >= 4 else r["rect"],
                            "win_origin": (0, 0)}
    out = desk._scroll_if_clipped(desk.rec, live(desk), 399)
    assert out["rect"] == (90, 300, 300, 330) and desk.scrolls.count("step") == 4


def test_a_tall_field_that_became_a_sliver_is_not_clicked_below(desk):
    desk.rec.update(rect=(90, 270, 1400, 310))
    desk._live = lambda r: {"rect": (90, 338, 1400, 340), "win_origin": (0, 0)}
    desk.focused = lambda: bool(desk.clicks)
    desk._focus_edit(desk.rec, live(desk), 9)
    assert desk.clicks == [(745, 339)]


@pytest.mark.parametrize("box", [(0, 100, 1500, 262), (0, 200, 1500, 270), (0, 260, 1500, 262), (0, 262, 1500, 500)])
def test_a_sliver_in_a_container_the_snapshot_left_out_is_not_clicked_below(desk, box):
    desk.boxes.insert(0, box)
    desk.focused = lambda: bool(desk.clicks)
    desk._focus_edit(desk.rec, live(desk), 9)
    assert desk.clicks == [(745, 261)]


def test_a_strip_that_is_not_a_code_editor_is_not_clicked_below(desk):
    desk.cls = "form-control"
    desk.focused = lambda: bool(desk.clicks)
    desk._focus_edit(desk.rec, live(desk), 9)
    assert desk.clicks == [(745, 261)]


def glide(desk, tops, every):
    """place() of an element that a scroll moves through `tops`, published once per `every` seconds."""
    start = desk.clock.t
    return lambda: tops[min(int((desk.clock.t - start) / every + 1e-6), len(tops) - 1)]


def test_a_position_published_late_is_not_taken_for_the_end(desk):
    place = glide(desk, [500, 440, 380, 300], 0.19)
    desk._wait_moved(place, 500)
    assert place() == 300


def test_a_scroll_that_starts_late_is_waited_for_before_the_retry_click(desk):
    desk.rec["rect"] = (90, 270, 1400, 310)
    t0 = []
    desk.pattern.ScrollIntoView = lambda waitTime=0.5: t0.append(desk.clock.t)
    desk._live = lambda r: {"rect": (90, 290, 1400, 330) if t0 and desk.clock.t - t0[0] >= 0.25 else r["rect"],
                            "win_origin": (0, 0)}
    assert desk._scroll_if_clipped(desk.rec, live(desk), 290, force=True)["rect"] == (90, 290, 1400, 330)


def test_a_plain_field_cut_to_a_strip_off_the_edge_is_scrolled_in(desk):
    desk.cls = "form-control"
    desk._scroll_if_clipped(desk.rec, live(desk), 261)
    assert "item" in desk.scrolls


def test_steps_go_on_when_a_container_that_can_still_scroll_reports_no_change(desk):
    desk.rec.update(role="button", rect=(90, 399, 300, 400), clip_y=(200, 400))
    desk.pattern.VerticalScrollPercent = 40.0                 # rounded: small steps do not show in it
    desk._live = lambda r: {"rect": (90, 300, 300, 330) if desk.scrolls.count("step") >= 5 else r["rect"],
                            "win_origin": (0, 0)}
    assert desk._scroll_if_clipped(desk.rec, live(desk), 399)["rect"] == (90, 300, 300, 330)


def test_an_editor_with_no_room_for_its_text_in_view_is_scrolled_in(desk):
    desk.rec.update(rect=(90, 336, 1400, 338), clip_y=(200, 340))
    desk._scroll_if_clipped(desk.rec, live(desk), 337)
    assert "item" in desk.scrolls


def test_a_scroll_published_after_the_old_wait_is_still_seen(desk):
    place = glide(desk, [500, 300], 0.6)
    desk._wait_moved(place, 500)
    assert place() == 300


def test_an_element_that_cannot_be_read_does_not_cut_the_wait(desk):
    def place():
        raise OSError("the list made this row again")
    desk._wait_moved(place, 500)
    assert desk.clock.t - 100 >= 0.5


def test_a_container_that_does_not_tell_its_position_is_still_scrolled(desk):
    class Pattern:
        VerticallyScrollable = True

        @property
        def VerticalScrollPercent(self):
            raise OSError("COM error")
    pattern = Pattern()
    pattern.ScrollIntoView, pattern.Scroll = desk.pattern.ScrollIntoView, desk.pattern.Scroll
    desk.pattern = pattern
    desk.rec.update(rect=(90, 500, 1400, 540), clip_y=(200, 400))
    desk._scroll_if_clipped(desk.rec, live(desk), 520)
    assert desk.scrolls.count("step") == 6


def test_the_desktop_above_the_window_does_not_count_as_a_container(desk):
    """UIA's root is the primary monitor only: a window on a monitor below it is outside of the root."""
    desk.handles = {2: 9}
    desk.boxes.append((0, -1080, 1500, 0))
    desk.focused = lambda: (745, 274) in desk.clicks
    assert desk._focus_edit(desk.rec, live(desk), 9) and desk.clicks == [(745, 274)]


def test_the_first_position_read_after_an_unreadable_one_is_not_a_move(desk):
    place = glide(desk, [500, 300], 0.3)
    desk._wait_moved(place, None)
    assert place() == 300


def test_a_row_that_cannot_be_read_before_a_step_is_still_scrolled(desk):
    desk.rec.update(rect=(90, 500, 1400, 540), clip_y=(200, 400))
    first = live(desk)
    desk._live = lambda r: {"rect": (90, 300, 1400, 340), "win_origin": (0, 0)} if "step" in desk.scrolls else None
    assert desk._scroll_if_clipped(desk.rec, first, 520)["rect"] == (90, 300, 1400, 340)


def test_a_container_a_hair_from_its_end_is_at_its_end(desk):
    desk.pattern.VerticalScrollPercent = 99.99
    desk.rec.update(rect=(90, 500, 1400, 540), clip_y=(200, 400))
    desk._scroll_if_clipped(desk.rec, live(desk), 520)
    assert desk.scrolls.count("step") == 2

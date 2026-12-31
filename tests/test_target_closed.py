"""An action whose window was closed must not land in the window the user has in front."""
from types import SimpleNamespace

import pytest

import winhands
from winhands import inputs, uia

GONE, USER, OWNER = 5, 77, 6


@pytest.fixture
def desk(monkeypatch):
    """The target GONE was closed; the user has USER in front. sent: where each key or text went."""
    d, sent = uia.Desk.__new__(uia.Desk), []
    win = lambda h: SimpleNamespace(NativeWindowHandle=h)
    d.__dict__.update(_win=win(GONE), _win_hwnd=GONE, ghosts={})
    d.stop, d._chat_guard, d.lock_window = (lambda: None), (lambda *a, **k: None), (lambda h: None)
    d.resolve = lambda *a: win(USER)
    d.front = SimpleNamespace(NativeWindowHandle=USER, Name="w", ProcessId=1)
    d._reset_wake = d._browser_key = lambda *a: sent.append(a) and False
    u = SimpleNamespace(IsWindow=lambda h: h in (USER, OWNER), GetForegroundWindow=lambda: USER)
    monkeypatch.setattr(winhands.winapi, "_u32", u)
    monkeypatch.setattr(inputs, "_u32", u)
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "vkey", lambda *a, **k: sent.append(k))
    monkeypatch.setattr(inputs, "vtext", lambda *a, **k: sent.append(k))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Notepad")
    return d, sent


@pytest.mark.parametrize("act", [lambda d: d.key("ctrl+w"), lambda d: d.type("abc"), lambda d: d.paste("abc"),
                                 lambda d: d.copy(), lambda d: d.open_url("https://a.example/")])
def test_nothing_is_sent_when_the_target_was_closed(desk, act):
    d, sent = desk
    with pytest.raises(inputs.TargetClosed, match="observe"):
        act(d)
    assert sent == []


def test_a_closed_dialog_still_goes_on_in_its_owner(desk):
    d, sent = desk
    d._dialog_owners = {GONE: OWNER}
    d.key("enter")
    assert sent[-1] == {"times": 1, "hwnd": USER}  # what resolve() answers: it knows the owner


def test_without_a_target_yet_the_window_in_front_is_used_as_before(desk):
    d, sent = desk
    d.__dict__.update(_win=None, _win_hwnd=0)
    d.key("enter")
    d.type("abc")
    assert [x["hwnd"] for x in sent if isinstance(x, dict)] == [USER, USER]


def test_raw_keys_do_not_fall_back_to_the_front_window(desk, monkeypatch):
    d, _ = desk
    monkeypatch.setattr(inputs, "target_hwnd", lambda: 0)
    monkeypatch.setattr(inputs, "target_closed", d.input_lost, raising=False)
    with pytest.raises(inputs.TargetClosed):
        inputs._resolve_hwnd_at()
    with pytest.raises(inputs.TargetClosed):
        inputs._resolve_hwnd_at(300, 200)                  # a point where the user's window is now
    assert inputs._resolve_hwnd_at(hwnd=USER) == USER      # a window named by the agent
    d.__dict__.update(_win=None, _win_hwnd=0)
    assert inputs._resolve_hwnd_at() == USER               # no target yet: as before


def _page(d, monkeypatch, new=()):
    """Every window shows a field called Note; new: windows opened by this action."""
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: SimpleNamespace(NativeWindowHandle=h))
    d.__dict__.update(flat={}, before={USER}, hidden=set(),
                      reg=SimpleNamespace(id_of=lambda n: n["id"], rec={}, current={}, snap={}, drop=lambda h: None))
    d._snap = lambda w: (None, [{"id": w.NativeWindowHandle, "role": "edit", "name": "Note", "value": "", "focused": False}])
    d._wins = lambda: {h: SimpleNamespace(NativeWindowHandle=h) for h in (USER, *new)}
    d._claimed = lambda h: False
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "app.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)


@pytest.mark.parametrize("act", [lambda d: d.type("abc", name="Note"), lambda d: d.paste("abc", name="Note"),
                                 lambda d: d.copy(name="Note"), lambda d: d.find(name="Note", fresh=True),
                                 lambda d: d.click(name="Note"), lambda d: d.set_value(name="Note", value="abc"),
                                 lambda d: d.wait_for(name="Note", timeout=.2), lambda d: d.menu("File"),
                                 lambda d: d.minimize()])
def test_a_name_is_not_looked_up_in_the_front_window_when_the_target_was_closed(desk, monkeypatch, act):
    d, sent = desk
    _page(d, monkeypatch)
    with pytest.raises(inputs.TargetClosed, match="observe"):
        act(d)
    assert sent == [] and d._win_hwnd == GONE


def test_a_window_opened_by_the_action_that_closed_the_target_is_still_found(desk, monkeypatch):
    d, _ = desk
    _page(d, monkeypatch, new=(88,))
    assert d.wait_for(name="Note", timeout=.2) == 88       # a splash screen gives way to the main window
    assert d.win.NativeWindowHandle == 88


def test_a_new_browser_window_is_not_taken_for_the_closed_one(desk, monkeypatch):
    d, _ = desk
    _page(d, monkeypatch, new=(88,))
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    with pytest.raises(inputs.TargetClosed):
        d.find(name="Note")


def test_a_name_is_looked_up_in_the_owner_of_a_closed_dialog(desk, monkeypatch):
    d, _ = desk
    _page(d, monkeypatch)
    d._dialog_owners = {GONE: OWNER}
    assert d.find(name="Note", raw=True) == [USER]         # what resolve() answers: it knows the owner


def test_click_text_does_not_read_the_front_window_when_the_target_was_closed(desk, monkeypatch):
    from winhands import server
    d, clicked = desk
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None})
    monkeypatch.setattr(server.vision, "find_text", lambda *a, **k: (1, 2))
    monkeypatch.setattr(inputs, "click_at", lambda *a, **k: clicked.append(a))
    with pytest.raises(inputs.TargetClosed):
        server._namespace(d, None)["click_text"]("Send")
    assert clicked == []


def test_a_shot_of_a_closed_window_is_not_clicked(desk, monkeypatch):
    from winhands import server
    d, clicked = desk
    shot = SimpleNamespace(id=1, hwnd=GONE, space="screen", box=(0, 0, 9, 9), to_screen=lambda x, y: (x, y),
                           contains_screen=lambda x, y: True)
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None})
    monkeypatch.setattr(server, "_u32", SimpleNamespace(IsWindow=lambda h: h == USER))
    monkeypatch.setattr(server.vision, "SHOTS", {1: shot})
    monkeypatch.setattr(inputs, "click_at", lambda *a, **k: clicked.append(a))
    d.win = SimpleNamespace(NativeWindowHandle=USER)       # the target is another window by now
    with pytest.raises(inputs.TargetClosed):
        server._namespace(d, None)["click_xy"](1, 2)
    assert clicked == []


def _real_resolve(d, monkeypatch):
    """resolve() itself, with every window enabled."""
    del d.resolve
    d._guard = d.ensure_ghost = lambda *a: None
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: SimpleNamespace(NativeWindowHandle=h, Name="w", ProcessId=1),
                             GetForegroundControl=lambda: SimpleNamespace(GetTopLevelControl=lambda: d.front))
    winhands.winapi._u32.IsWindowEnabled = lambda h: True
    d._dialog_owners = {GONE: OWNER}


def test_every_action_after_a_dialog_closes_goes_to_its_owner(desk, monkeypatch):
    d, sent = desk
    _real_resolve(d, monkeypatch)
    d._chat_guard = lambda *a, **k: d.resolve()             # Enter looks the window up once more
    d.key("enter")
    d.type("abc")
    d.key("tab")
    assert [x["hwnd"] for x in sent if isinstance(x, dict)] == [OWNER] * 3 and d._win_hwnd == OWNER


def test_names_are_looked_up_in_the_owner_as_many_times_as_needed(desk, monkeypatch):
    d, _ = desk
    _page(d, monkeypatch)
    _real_resolve(d, monkeypatch)
    assert d.find(name="Other").startswith("(none)")
    assert d.find(name="Note", raw=True) == d.find(name="Note", raw=True, fresh=True) == [OWNER]


def test_raw_input_goes_on_in_the_owner_of_a_closed_dialog(desk, monkeypatch):
    d, _ = desk
    assert d.live_hwnd() == 0 and d.input_lost()
    d._dialog_owners = {GONE: OWNER}
    assert d.live_hwnd() == OWNER and not d.input_lost()


def test_the_front_window_is_shown_but_never_becomes_the_target(desk, monkeypatch):
    d, sent = desk
    _real_resolve(d, monkeypatch)
    d._dialog_owners = {}
    d.__dict__.update(hidden=set(), before={USER}, canvas={}, last={}, flat={}, _acted=True)
    d.reg = SimpleNamespace(lines=lambda f: [], id_of=lambda n: 1)
    d.check_ghosts = lambda: None
    tree = {"rect": (0, 0, 9, 9)}
    d._snap = lambda w: ([tree], [])
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [USER, 88])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "w")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")   # 88: one more browser window, maybe the user's
    monkeypatch.setattr(winhands.desk_tree, "canvas_like", lambda *a: False)
    monkeypatch.setattr(winhands.desk_tree, "render", lambda *a: "")
    monkeypatch.setattr(winhands.desk_tree, "trim_browser_chrome", lambda t: t)
    d._claimed = lambda h: False
    assert f"hwnd={USER}" in d._after_action()
    for act in (lambda: d.key("ctrl+s"), lambda: d.type("abc"), lambda: d.focus()):
        with pytest.raises(inputs.TargetClosed):
            act()
    assert sent == []
    d.observe(USER)                                             # chosen by the agent
    d.key("ctrl+s")
    assert sent[-1]["hwnd"] == USER


@pytest.mark.parametrize("take", ["show", "observe"])
def test_a_shot_of_the_front_window_taken_because_the_target_was_closed_is_not_clicked(desk, monkeypatch, take):
    from winhands import server, vision
    d, clicked = desk
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None})
    monkeypatch.setattr(server, "_u32", SimpleNamespace(IsWindow=lambda h: h == USER))
    monkeypatch.setattr(vision, "SHOTS", {})
    monkeypatch.setattr(vision, "pending", [])

    def make_shot(*a, hwnd=None, **k):
        vision.SHOTS[1] = vision.Shot(1, (0, 0, 9, 9), 1.0, 0, (9, 9), hwnd=hwnd or 0)
        return vision.SHOTS[1], b""
    monkeypatch.setattr(vision, "make_shot", make_shot)
    monkeypatch.setattr(inputs, "click_at", lambda *a, **k: clicked.append(a))
    monkeypatch.setattr(inputs, "vclick_at", lambda *a, **k: clicked.append(a))
    ns = server._namespace(d, None)
    ns["show"]() if take == "show" else server._observe_body(None, "shot", None, False, False, 4, .25, 1280)
    for real in (False, True):
        with pytest.raises(inputs.TargetClosed, match="closed"):
            ns["click_xy"](1, 2, real=real)
    assert clicked == []

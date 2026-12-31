"""open_url(): an address opens in a window of winhands' own, without the keyboard or the clipboard of the user."""
import json
from types import SimpleNamespace

import pytest

import winhands
from winhands import inputs, uia

TARGET, OWN, FRONT = 5, 9, 77
PRIVATE = getattr(winhands.browser, "_private_window", None)
CMD = r'"C:\Apps\brave.exe" --profile-directory="Profile 3"'
CHILD = 0x40000000


@pytest.fixture
def desk(monkeypatch, tmp_path):
    """A browser: `tabs` of the own window (the last one is selected) and what each click did."""
    d = uia.Desk.__new__(uia.Desk)
    s = SimpleNamespace(tabs=[], launched=[], opened=[], style={OWN: 0}, marked=[], posted=[], front=0, windows={TARGET},
                        answers=True, private=False)
    d.stop, d.deny, d.ghosts, d.win = (lambda: None), (), {}, SimpleNamespace(NativeWindowHandle=TARGET)
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: SimpleNamespace(NativeWindowHandle=h))

    def app(cmd, title=None, timeout=0, background=False):
        s.launched.append((cmd, background))
        s.windows.add(OWN)
        s.tabs[:] = [title]
        d.win = SimpleNamespace(NativeWindowHandle=OWN)

    def nodes(h):
        return ([{"role": "button", "name": "Open address", "rect": (0, 100, 10, 110)}]
                + [{"role": "tab item", "name": t, "rect": (100 * i, 0, 100 * i + 10, 10)} for i, t in enumerate(s.tabs)])

    def click(x, y, hwnd=None):
        inputs._look()
        s.marked.append(bool(s.style[OWN] & CHILD))
        if y > 50 and s.answers:
            js = next((tmp_path / "open").glob("*.js")).read_text(encoding="utf-8")
            s.opened.append(json.loads(js.split("=", 1)[1]))
            s.tabs.append(f"Page {len(s.opened)} - Brave")
        elif y <= 50:
            s.tabs.append(s.tabs.pop(x // 100))
    for n, f in {"app": app, "_opener_nodes": nodes, "resolve": lambda *a: d.win, "_is_strip_tab": lambda h, y: True}.items():
        setattr(d, n, f)
    t = [0.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(uia.time, "sleep", lambda x: t.__setitem__(0, t[0] + x))
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(winhands.browser, "_browser_command", lambda h: CMD if h in (TARGET, OWN) else "")
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: s.tabs[-1] if h == OWN and s.tabs else "Target - Brave")
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: sorted(s.windows))
    monkeypatch.setattr(winhands.browser, "_private_window", lambda ctl: s.private, raising=False)
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: True)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: h)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda p: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: h in s.windows, GetForegroundWindow=lambda: s.front, GetAncestor=lambda h, f: h,
        PostMessageW=lambda h, m, w, l: s.posted.append((h, m))))
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        GetWindowLongW=lambda h, i: s.style[h], SetWindowLongW=lambda h, i, v: s.style.__setitem__(h, v)))
    monkeypatch.setattr(inputs, "vclick_at", click)
    monkeypatch.setattr(inputs, "check", None)
    return d, s


URL = "https://a.example/_api/items?$filter=Title eq 'Obra \"Ñu\" & <b>' and x</script>" + "y" * 2000


def test_the_address_arrives_whole_in_the_same_profile(desk, tmp_path):
    d, s = desk
    assert d.open_url(URL) == "Page 1 - Brave"
    assert s.opened == [URL] and d.win.NativeWindowHandle == OWN
    (cmd, background), = s.launched
    assert cmd.startswith(CMD + " --new-window \"file:///") and background
    assert not list((tmp_path / "open").glob("*.js"))  # an address can carry a token: it does not stay on disk


def test_its_window_cannot_take_the_keyboard_while_the_page_loads(desk):
    d, s = desk
    d.open_url(URL)
    assert s.marked == [True] and s.style[OWN] == 0


def test_the_next_address_uses_the_same_window(desk):
    d, s = desk
    d.open_url("https://a.example/1")
    d.win = SimpleNamespace(NativeWindowHandle=TARGET)
    d.open_url("https://a.example/2")  # the first page is still open: back to the tab of winhands first
    assert len(s.launched) == 1 and s.opened == ["https://a.example/1", "https://a.example/2"]
    assert s.marked == [True] * 3 and d.win.NativeWindowHandle == OWN


def test_a_window_the_user_closed_is_made_again(desk):
    d, s = desk
    d.open_url("https://a.example/1")
    s.windows.discard(OWN)
    d.win = SimpleNamespace(NativeWindowHandle=TARGET)
    d.open_url("https://a.example/2")
    assert len(s.launched) == 2 and s.opened[-1] == "https://a.example/2"


def test_when_nothing_opens_it_says_so_and_leaves_no_mark(desk, tmp_path):
    d, s = desk
    s.answers = False
    with pytest.raises(RuntimeError, match="did not open the address"):
        d.open_url(URL)
    assert s.style[OWN] == 0 and not list((tmp_path / "open").glob("*.js"))


@pytest.mark.parametrize("url", ["javascript:alert(1)", "file:///C:/x", "a.example", "", "https://", "--flag"])
def test_only_whole_web_addresses(desk, url):
    d, s = desk
    with pytest.raises(ValueError):
        d.open_url(url)
    assert s.launched == []


def test_it_needs_a_browser_as_target(desk, monkeypatch):
    d, s = desk
    monkeypatch.setattr(winhands.browser, "_browser_command", lambda h: "")
    with pytest.raises(RuntimeError, match="observe\\(target='Brave'\\)"):
        d.open_url(URL)
    assert s.launched == []


def test_its_window_is_made_in_a_pause_of_the_user(desk, monkeypatch):
    d, s = desk
    s.front = FRONT
    monkeypatch.setattr(inputs.RealInput, "idle", lambda self: 0.1)
    with pytest.raises(inputs.UserInFront, match="Nothing was done"):
        d.open_url(URL)
    assert s.launched == []
    monkeypatch.setattr(inputs.RealInput, "idle", lambda self: 9)
    d.open_url(URL)
    monkeypatch.setattr(inputs.RealInput, "idle", lambda self: 0.1)
    d.open_url(URL)  # from then on it takes nothing from them: no wait
    assert len(s.launched) == 1 and len(s.opened) == 2


def test_done_closes_its_window_only_when_no_page_is_left(desk, tmp_path):
    d, s = desk
    d.open_url(URL)
    d.close_openers()
    assert s.posted == []  # a page the agent opened may hold unsaved work
    s.tabs.pop()
    d.close_openers()
    assert s.posted == [(OWN, 0x10)] and not list((tmp_path / "open").iterdir()) and d._openers == {}


def test_a_window_closed_while_the_page_loads_is_an_error(desk, monkeypatch):
    d, s = desk
    click = inputs.vclick_at

    def closes(x, y, hwnd=None):
        click(x, y, hwnd)
        s.windows.discard(OWN)
        s.tabs[:] = [""]
    monkeypatch.setattr(inputs, "vclick_at", closes)
    with pytest.raises(inputs.TargetClosed, match="closed"):
        d.open_url(URL)


def test_the_page_before_is_forgotten(desk):
    d, s = desk
    d.flat = {OWN: ["what find() saw in the page before"], TARGET: ["kept"]}
    d.open_url(URL)
    assert d.flat == {TARGET: ["kept"]}


def late(d, s, monkeypatch, reads, rect=(0, 100, 10, 110)):
    """The browser gives the page of winhands without its button for the first `reads` looks."""
    nodes, n = d._opener_nodes, [0]

    def look(h):
        n[0] += 1
        out = nodes(h)
        if n[0] <= reads:
            return [x for x in out if x["name"] != "Open address"]
        return [dict(x, rect=rect) if x["name"] == "Open address" else x for x in out]
    d._opener_nodes = look
    return n


def test_it_waits_for_its_page_to_be_ready(desk, monkeypatch):
    d, s = desk
    late(d, s, monkeypatch, 5)
    assert d.open_url(URL) == "Page 1 - Brave" and s.opened == [URL]


def test_a_page_that_is_never_ready_ends_in_an_error_with_nothing_pressed(desk, monkeypatch):
    d, s = desk
    late(d, s, monkeypatch, 10 ** 9)
    t = uia.time.monotonic()
    with pytest.raises(RuntimeError, match="does not answer. Nothing was opened"):
        d.open_url(URL)
    assert uia.time.monotonic() - t < 6 and s.marked == [] and s.opened == [] and s.style[OWN] == 0


def test_a_button_without_a_place_yet_is_not_pressed(desk, monkeypatch):
    d, s = desk
    late(d, s, monkeypatch, 0, rect=(0, 0, 0, 0))
    with pytest.raises(RuntimeError, match="does not answer. Nothing was opened"):
        d.open_url(URL)
    assert s.marked == []


def test_its_window_closed_while_waiting_ends_at_once(desk, monkeypatch):
    d, s = desk
    n = late(d, s, monkeypatch, 10 ** 9)
    look = d._opener_nodes

    def closes(h):
        s.windows.discard(OWN)
        return look(h)
    d._opener_nodes = closes
    with pytest.raises(inputs.TargetClosed):
        d.open_url(URL)
    assert n[0] <= 2 and s.marked == []


def test_its_tab_is_found_when_the_browser_adds_its_memory_to_the_name(desk):
    d, s = desk
    d.open_url("https://a.example/1")
    nodes = d._opener_nodes
    d._opener_nodes = lambda h: [dict(x, name=f"Uso de memoria de {x['name']}: 18,8 MB") if x["role"] == "tab item" else x
                                 for x in nodes(h)]
    d.win = SimpleNamespace(NativeWindowHandle=TARGET)
    d.open_url("https://a.example/2")
    assert len(s.launched) == 1 and s.opened[-1] == "https://a.example/2"


@pytest.mark.parametrize("private", [True, None])               # None: it cannot be told
def test_an_address_of_a_private_window_never_goes_to_the_normal_profile(desk, private):
    d, s = desk
    s.private = private
    with pytest.raises(RuntimeError, match="private"):
        d.open_url(URL)
    assert s.launched == []


@pytest.mark.parametrize("name, private", [
    ("Correo - Google Chrome", False), ("Correo - Google Chrome - Ana (trabajo)", False), ("a (b) - Brave", False),
    ("Correo - Google Chrome (inc\u00f3gnito)", True), ("x - Brave (Privado)", True),
    ("Page - Thorium (Incognito)", True), ("Page - Other (Incognito)", None),
    ("x - Perfil 1: Microsoft\u200b Edge", False), ("x - Microsoft\u200b Edge (InPrivate)", True), (None, None)])
def test_a_private_window_is_known_by_the_name_of_its_root_view(name, private):
    view = SimpleNamespace(ClassName="BraveBrowserRootView", Name=name, GetChildren=list)
    kids = [SimpleNamespace(ClassName="Other", Name="", GetChildren=lambda: [view] if name else [])]
    assert PRIVATE(SimpleNamespace(ClassName="Chrome_WidgetWin_1", Name="x", GetChildren=lambda: kids)) is private


def test_it_says_so_when_the_page_does_not_load(desk, monkeypatch):
    d, s = desk
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Untitled - Brave" if s.opened else s.tabs[-1])
    with pytest.raises(TimeoutError, match="has not loaded"):
        d.open_url(URL, timeout=3)


def test_a_window_that_opened_too_late_is_used_next_time_or_closed_at_the_end(desk):
    d, s = desk
    launch = d.app

    def late(cmd, title=None, **kw):
        launch(cmd, title=title, **kw)
        d.win = SimpleNamespace(NativeWindowHandle=TARGET)
        raise TimeoutError("no new window")
    d.app, parked = late, []
    d.minimize = lambda h: parked.append(h) or setattr(d, "win", SimpleNamespace(NativeWindowHandle=h))
    with pytest.raises(TimeoutError):
        d.open_url(URL)
    assert d.open_url(URL) == "Page 1 - Brave"
    assert len(s.launched) == 1 and parked == [OWN]
    d.__dict__.update(_openers={})
    s.windows.discard(OWN)
    with pytest.raises(TimeoutError):
        d.open_url(URL)
    d.close_openers()
    assert s.posted == [(OWN, 0x10)]


def test_a_download_is_not_a_page_that_loaded(desk, monkeypatch):
    d, s = desk
    until = d._until_titled

    def closes(*a):                                             # the browser closes the empty tab: winhands' page again
        s.tabs.pop()
        return until(*a)
    d._until_titled = closes
    with pytest.raises(TimeoutError, match="download"):
        d.open_url("https://a.example/file.zip")


def test_closing_its_window_gives_the_target_back(desk):
    d, s = desk
    d.open_url(URL)
    s.tabs.pop()                                                # ctrl+w
    d.close_openers()
    s.windows.discard(OWN)
    assert s.posted == [(OWN, 0x10)] and d.win.NativeWindowHandle == TARGET and not d.target_closed()


@pytest.mark.parametrize("title", ["Sin t\u00edtulo - Brave", "Sin t\u00edtulo - Perfil 1: Microsoft\u200b Edge",
    "Sin t\u00edtulo y 1 p\u00e1gina m\u00e1s - Personal: Microsoft\u200b Edge",
    "Untitled and 1 more page - Personal - Microsoft\u200b Edge"])
def test_a_tab_without_a_page_yet_has_not_loaded(desk, monkeypatch, title):
    d, s = desk
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: title if s.opened else s.tabs[-1])
    with pytest.raises(TimeoutError, match="has not loaded"):
        d.open_url(URL, timeout=3)


@pytest.mark.parametrize("title", ["Untitled - Notes - Brave", "Pedidos y 1 p\u00e1gina m\u00e1s - Personal: Microsoft\u200b Edge"])
def test_a_page_with_a_title_has_loaded(desk, monkeypatch, title):
    d, s = desk
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: title if s.opened else s.tabs[-1])
    assert d.open_url(URL, timeout=3) == title


def test_when_nothing_opens_the_target_is_the_window_from_before(desk):
    d, s = desk
    s.answers = False
    with pytest.raises(RuntimeError, match="did not open the address"):
        d.open_url(URL)
    assert d.win.NativeWindowHandle == TARGET
    s.answers = True
    assert d.open_url(URL) == "Page 1 - Brave" and d.win.NativeWindowHandle == OWN


def test_its_tab_that_cannot_be_read_for_a_moment(desk):
    d, s = desk
    d.open_url("https://a.example/1")
    nodes, n = d._opener_nodes, [0]

    def blind(h):
        n[0] += 1
        return [x for x in nodes(h) if x["role"] != "tab item" or not 1 < n[0] < 5]  # _opener() saw it, then it is gone
    d._opener_nodes = blind
    d.open_url("https://a.example/2")
    assert s.opened[-1] == "https://a.example/2"
    d._opener_nodes = lambda h, n=[0]: n.append(1) or [x for x in nodes(h) if x["role"] != "tab item" or len(n) < 3]
    with pytest.raises(RuntimeError, match="Nothing was opened"):
        d.open_url("https://a.example/3")


def test_the_window_that_opens_addresses_closed_at_once_is_not_the_users_window(desk):
    d, s = desk
    d.app = lambda cmd, title=None, timeout=0, background=False: "handed off to existing window"  # the target stays
    with pytest.raises(RuntimeError, match="Nothing was opened"):
        d.open_url(URL)
    assert not d._openers and s.marked == [] and s.opened == [] and d.win.NativeWindowHandle == TARGET


def _with_denylist(d):
    """resolve() as it is: it refuses a window whose title has a word of the denylist."""
    d.deny = ("banco",)
    d._win_name = lambda w, h=0: winhands.winapi._title(w.NativeWindowHandle)

    def resolve(target=None):
        d._guard(d.win)
        return d.win
    d.resolve = resolve


def test_a_page_on_the_denylist_does_not_break_the_next_addresses(desk):
    d, s = desk
    _with_denylist(d)
    click = inputs.vclick_at

    def news(x, y, hwnd=None):
        click(x, y, hwnd=hwnd)
        if y > 50 and len(s.opened) == 1:
            s.tabs[-1] = "Banco Central - Brave"
    inputs.vclick_at = news
    with pytest.raises(PermissionError, match="denylist"):
        d.open_url("https://a.example/1")
    assert d.open_url("https://a.example/2") == "Page 2 - Brave"  # in a new window: the other one is not touched
    assert len(s.launched) == 2 and len(d._openers) == 1


def test_a_target_on_the_denylist_is_still_refused(desk):
    d, s = desk
    _with_denylist(d)
    d.deny = ("target",)
    with pytest.raises(PermissionError):
        d.open_url(URL)
    assert s.launched == [] and s.opened == []


def test_its_window_is_a_normal_one_while_the_page_loads(desk):
    """What the page opens meanwhile needs its owner: without it, nothing keeps it off the user's screen."""
    d, s = desk
    seen, wait = [], d._until_titled

    def loading(h, timeout, mark):
        seen.append(bool(s.style[OWN] & CHILD))
        return wait(h, timeout, mark)
    d._until_titled = loading
    d.open_url(URL)
    assert s.marked == [True] and seen == [False]


def test_a_failed_launch_after_a_page_on_the_denylist_can_be_tried_again(desk):
    d, s = desk
    _with_denylist(d)
    d.open_url("https://a.example/1")
    s.tabs[-1] = "Banco Central - Brave"
    app = d.app

    def busy(*a, **k):
        raise TimeoutError("no new window after launching")
    d.app = busy
    with pytest.raises(TimeoutError):
        d.open_url("https://a.example/2")
    d.app = app
    d._lost_openers.clear()
    assert d.open_url("https://a.example/3") == "Page 2 - Brave"

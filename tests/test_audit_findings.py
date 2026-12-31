"""Bugs found by the audit of 0.6.0. Every Windows call that would click, type or launch is faked."""
import ctypes, sys, pathlib
from types import SimpleNamespace
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
from winhands import inputs, server, uia, vision

from test_cdp import _clickable_desk, _desk as _tab_desk, _keys_sent, _node as _tab_node, _typing_desk

H = 111


def _nd(role, name="", rect=(0, 0, 100, 20), **kw):
    return {"role": role, "name": name, "value": "", "rect": rect, "children": [], "hwnd": H, **kw}


class _User32:
    """Records the messages; everything else answers 1."""
    def __init__(self):
        self.sent, self.mods, self.real = [], [], inputs._u32

    def __getattr__(self, name):
        if name in ("MapVirtualKeyW", "VkKeyScanW"):
            return getattr(self.real, name)

        def call(*a):
            if name in ("PostMessageW", "SendMessageTimeoutW"):
                self.sent.append((a[1], a[2], a[3]))
            if name == "SetKeyboardState":
                self.mods.append({i for i, b in enumerate(bytes(a[0])) if b & 0x80})
            return 1
        return call


@pytest.fixture
def u32(monkeypatch):
    u = _User32()
    monkeypatch.setattr(inputs, "_u32", u)
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "virtual", True)
    for name, value in dict(_resolve_hwnd_at=lambda *a, **k: H, _child_target=lambda *a, **k: H,
                            _class_name=lambda h: "Edit", _page_focus=lambda *a, **k: None,
                            _mark_action=lambda: None, _posted=lambda *a: None, sleep=lambda s: None,
                            notify_move=lambda *a: None, notify_click=lambda *a: None,
                            _client_lp=lambda h, x, y: (round(x), round(y))).items():
        monkeypatch.setattr(inputs, name, value)
    return u


@pytest.fixture
def desk(monkeypatch):
    """A Desk over one native window, with a button and a field; clicks and texts are recorded in d.did."""
    d = object.__new__(uia.Desk)
    d.did, d.flat, d.ghosts, d.confirmed, d.hidden = [], {}, {}, False, set()
    d.stop = lambda: None
    d.recs = {1: _nd("button", "Eliminar"), 2: _nd("edit", "Nota", settable=True), 3: _nd("button", "Abrir")}
    d._id = lambda i, name, role, **k: i
    d._checked = lambda i, **k: (d.recs[i], {"rect": d.recs[i]["rect"]})
    d._ctl = lambda rec: SimpleNamespace(GetInvokePattern=lambda: SimpleNamespace(Invoke=lambda **k: d.did.append("invoke")))
    d._reset_wake = lambda h: None
    d._row_center = lambda rec, live: (50, 10)
    d._inner_edit = lambda i, rec: i
    win = SimpleNamespace(NativeWindowHandle=H, Name="Documento", ProcessId=1)
    d.win = win
    d.resolve = lambda target=None: win
    d._top_of = lambda rec: win
    d._target_there = lambda: None
    monkeypatch.setattr(uia, "_class_name", lambda h: "Edit")
    monkeypatch.setattr(uia, "_exe", lambda pid: "app.exe")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "_child_target", lambda *a, **k: H)
    for name in ("notify_click", "notify_move"):
        monkeypatch.setattr(inputs, name, lambda *a: None)
    monkeypatch.setattr(inputs, "vclick_at", lambda x, y, *a, **k: d.did.append(("click", x, y)))
    monkeypatch.setattr(inputs, "vtext", lambda s, **k: d.did.append(("text", s)))
    monkeypatch.setattr(inputs, "vkey", lambda s, *a, **k: d.did.append(("key", s)))
    return d


def _ns(monkeypatch, d, c=None):
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    monkeypatch.setattr(vision, "pending", [])
    return server._namespace(d, c)


# ---------- the server survives a stop ----------

def test_a_stop_that_reaches_a_tool_becomes_an_error_and_not_the_end_of_the_server(monkeypatch):
    """The MCP library does not catch a BaseException: it closed the connection, and every later call failed."""
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(server, "EXEC", ThreadPoolExecutor(1))
    for exc in (server.Killed("stopped"), server.UserInterrupt("touched"), server.RunTimeout("late")):
        def tool(e=exc):
            raise e
        out = server._submit(tool, timeout=5)
        assert out[0].startswith("ERROR: ") and str(exc) in out[0]


def test_observe_after_a_stopped_run_reads_the_window(monkeypatch):
    d = SimpleNamespace(windows=lambda: (server._check(), "hwnd=1")[1], unlock_windows=lambda clear_claims: None, ghosts={},
                        has_bg_state=lambda: False)
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None, "overlay": None, "killed": True,
                                          "user": True, "timed_out": True})
    monkeypatch.setattr(server, "FOCUS", SimpleNamespace(arm=lambda *a, **k: None, disarm=lambda *a, **k: None))
    monkeypatch.setattr(server, "_get_cdp", lambda create=False: None)
    assert "hwnd=1" in server._observe(None, "windows", None, False, False, 4, 0.25, 1280)[0]


# ---------- text and keys ----------

def test_type_does_not_write_again_what_a_busy_app_may_still_take(desk):
    def late(rec, text):
        raise inputs.InputNotDelivered("busy")
    desk._set_text = late
    with pytest.raises(inputs.InputNotDelivered):
        desk.type("invoice 42", id=2)
    assert desk.did == []


def test_type_does_not_write_again_when_only_enter_failed(desk, monkeypatch):
    desk._set_text = lambda rec, text: desk.did.append(("set", text))

    def refuse(*a, **k):
        raise inputs.InputNotDelivered("busy")
    monkeypatch.setattr(inputs, "vkey", refuse)
    with pytest.raises(inputs.InputNotDelivered):
        desk.type("invoice 42", id=2, enter=True)
    assert [x for x in desk.did if x[0] in ("set", "text")] == [("set", "invoice 42")]


def test_type_still_types_into_a_field_that_cannot_be_set(desk):
    def unsupported(rec, text):
        raise ValueError("no ValuePattern")
    desk._set_text = unsupported
    desk.type("hola", id=2)
    assert ("text", "hola") in desk.did


def test_control_is_ctrl_and_an_unknown_modifier_is_refused(u32):
    inputs._vkey_at(H, "control+s", 1)
    assert 0x11 in u32.mods[0]
    u32.sent.clear()
    for spec in ("win+d", "cmd+s", "hyper+x"):
        with pytest.raises(ValueError, match="modifier"):
            inputs._vkey_at(H, spec, 1)
    assert u32.sent == []                                        # no bare letter reached the document
    assert inputs.combo("control + s") == inputs.combo("ctrl+s")


def test_windows_line_endings_are_one_enter(u32):
    inputs._vtext_at(H, "a\r\nb\rc")
    assert [w for _, w, _ in u32.sent] == [ord("a"), 0x0D, ord("b"), 0x0D, ord("c")]


def test_real_text_takes_windows_line_endings_as_one_enter(monkeypatch):
    got = []
    monkeypatch.setattr(inputs, "_background_target", lambda: None)
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "send", lambda *a: got.append(len(a)))
    monkeypatch.setattr(inputs, "press", lambda k, **kw: got.append(k))
    inputs.text("a\r\nb")
    assert got == [2, "enter", 2]


def _wheel_total(u):
    signed = [(w >> 16) - 0x10000 if w >> 16 & 0x8000 else w >> 16 for m, w, _ in u.sent if m == 0x020A]
    return sum(signed) / 120, signed


def test_a_large_wheel_never_turns_the_other_way(u32):
    inputs.vwheel(-300, 10, 10, hwnd=H)
    total, parts = _wheel_total(u32)
    assert total == -300 and all(p < 0 for p in parts)
    u32.sent.clear()
    inputs.vwheel(0.5, 10, 10, hwnd=H)
    assert _wheel_total(u32) == (0.5, [60])


def test_wheel_takes_a_large_value_as_pixels(monkeypatch, desk):
    got = []
    monkeypatch.setattr(inputs, "wheel", lambda clicks, real=False, x=None, y=None: got.append(clicks))
    ns = _ns(monkeypatch, desk)
    for v in (-300, 800, -3, 40):
        ns["wheel"](v)
    assert got == [-3, 8, -3, 40]


def test_a_drag_that_is_stopped_goes_back_instead_of_dropping(u32, monkeypatch):
    left = [3]

    def stop():
        left[0] -= 1
        if left[0] < 0:
            raise server.Killed("stopped")
    monkeypatch.setattr(inputs, "check", stop)
    monkeypatch.setattr(inputs, "vmove", lambda *a, **k: None)
    with pytest.raises(server.Killed):
        inputs.vdrag([(5, 5), (500, 500)], hwnd=H)
    assert u32.sent[-2:] == [(0x0200, 1, (5, 5)), (0x0202, 0, (5, 5))]
    monkeypatch.setattr(inputs, "check", None)
    inputs.vdrag([(5, 5), (500, 500)], hwnd=H)
    assert u32.sent[-1] == (0x0202, 0, (500, 500))               # one that ends does drop


def test_a_stopped_drag_in_the_browser_goes_back_too():
    c, _ = _clickable_desk([_tab_node(7, "button", "Next")], {})
    left = [3]

    def stop():
        left[0] -= 1
        if left[0] < 0:
            raise server.Killed("stopped")
    c.stop = stop
    with pytest.raises(server.Killed):
        c.drag([(5, 5), (500, 500)])
    assert c.cli.mouse("mouseReleased") == [(5, 5)]


# ---------- what needs the user's yes ----------

def test_action_asks_like_click_does(desk):
    for what in ("invoke", "toggle", "select"):
        with pytest.raises(uia.GuardBlocked):
            desk.action(1, what)
    assert desk.did == []
    desk.action(3, "invoke")
    desk.confirmed = True
    desk.action(1, "invoke")
    assert desk.did == ["invoke", "invoke"]


def test_action_that_clicks_in_a_browser_asks_too(desk, monkeypatch):
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    with pytest.raises(uia.GuardBlocked):
        desk.action(1, "expand")
    assert desk.did == []


def test_click_text_asks_before_a_risky_word(desk, monkeypatch):
    monkeypatch.setattr(vision, "find_text", lambda *a, **k: (50, 10))
    monkeypatch.setattr(inputs, "click_at", lambda *a, **k: desk.did.append("click_at"))
    ns = _ns(monkeypatch, desk)
    with pytest.raises(uia.GuardBlocked):
        ns["click_text"]("Eliminar")
    assert desk.did == []
    ns["click_text"]("Abrir")
    desk.confirmed = True
    ns["click_text"]("Eliminar")
    assert desk.did == ["click_at", "click_at"]


def _chat(desk, monkeypatch):
    desk.win.Name = "Telegram"
    monkeypatch.setattr(uia, "_exe", lambda pid: "Telegram.exe")
    monkeypatch.setattr(uia, "_title", lambda h: "Telegram")
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_root_owner", lambda h: h, raising=False)


def test_a_line_break_in_a_chat_app_asks_like_enter(desk, monkeypatch):
    _chat(desk, monkeypatch)
    desk.recs[2]["settable"] = False
    for kw in ({}, {"id": 2}):
        with pytest.raises(uia.GuardBlocked):
            desk.type("hola\n", **kw)
    assert not [x for x in desk.did if x[0] == "text"]
    desk.type("hola")
    assert ("text", "hola") in desk.did


def test_a_line_break_in_any_other_app_does_not_ask(desk):
    desk.type("a\nb")
    assert desk.did == [("text", "a\nb")]


def test_enter_with_spaces_in_the_shortcut_asks_too(desk, monkeypatch):
    _chat(desk, monkeypatch)
    with pytest.raises(uia.GuardBlocked):
        desk.key("ctrl + enter")
    c, _ = _tab_desk({}, [], title="WhatsApp Web", url="https://web.whatsapp.com")
    with pytest.raises(uia.GuardBlocked):
        c.key("ctrl + enter")


def test_a_line_break_typed_key_by_key_in_a_browser_chat_asks(desk):
    c, _ = _tab_desk({}, [], title="WhatsApp Web", url="https://web.whatsapp.com")
    with pytest.raises(uia.GuardBlocked):
        c.type("hola\n", keys=True)
    assert _keys_sent(c) == []


@pytest.mark.parametrize("call", [
    ("press", "enter"), ("press", "ctrl+enter"), ("vkey", "enter"), ("vkey", "Return"), ("hold", "enter", 0.1),
    ("key_down", "enter"), ("type_keys", "hola\n"), ("vtext", "hola\n")])
def test_every_helper_that_presses_enter_asks_in_a_chat_app(desk, monkeypatch, call):
    _chat(desk, monkeypatch)
    sent = []
    for name in ("press", "vkey", "hold", "key_down", "type_keys", "vtext"):
        monkeypatch.setattr(inputs, name, lambda spec, *a, _n=name, **k: sent.append(_n))
    monkeypatch.setattr(inputs, "_background_target", lambda: H)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: H)
    monkeypatch.setattr(inputs, "_foreground", lambda: H)
    ns = _ns(monkeypatch, desk)
    with pytest.raises(uia.GuardBlocked):
        ns[call[0]](*call[1:])
    assert sent == []
    with pytest.raises(uia.GuardBlocked):
        ns["press"](spec="enter")                                # by its name too
    ns["press"]("a")
    ns["vtext"]("hola")
    desk.confirmed = True
    ns[call[0]](*call[1:])
    assert sent == ["press", "vtext", call[0]]


def test_app_asks_before_it_hands_commands_to_a_shell(desk, monkeypatch):
    ran = []
    desk._spawn = lambda cmd, show=None, **k: ran.append(cmd)
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [])
    monkeypatch.setattr(uia, "_user_window", lambda h: False)
    for cmd in (r"cmd /c del /q C:\x\*.docx", "powershell -c ls", '"C:\\Windows\\System32\\cmd.exe" /c dir', "PWSH.exe -c 1",
                "mshta http://x.test/a.hta"):
        with pytest.raises(uia.GuardBlocked, match="confirm=True"):
            desk.app(cmd, timeout=0)
    assert ran == []
    for cmd in ("notepad.exe a.txt", "powershell"):              # a console with nothing to run is just a window
        with pytest.raises(TimeoutError):
            desk.app(cmd, timeout=0)
    desk.confirmed = True
    with pytest.raises(TimeoutError):
        desk.app("cmd /c dir", timeout=0)
    assert ran == ["notepad.exe a.txt", "powershell", "cmd /c dir"]


def test_a_program_that_is_not_found_is_never_given_to_the_shell(monkeypatch):
    import subprocess
    opened = []

    def popen(cmd, shell=False, **k):
        opened.append((cmd, shell))
        if not shell:
            raise FileNotFoundError(2, "not found")
    monkeypatch.setitem(sys.modules, "win32com", None)           # WMI is not there: the fallback runs
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(FileNotFoundError, match="nonexistent-xyz"):
        uia.Desk._spawn("nonexistent-xyz & del a.txt")
    assert opened and not any(shell for _, shell in opened)
    opened.clear()
    uia.Desk._spawn("nonexistent-xyz & echo 1", shell=True)      # only with the user's yes
    assert opened == [("nonexistent-xyz & echo 1", True)]


def test_a_script_on_the_path_runs_but_not_with_shell_syntax(monkeypatch, tmp_path):
    import subprocess
    tool = tmp_path / "mytool.cmd"
    tool.write_text("@echo off\n")
    opened = []
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    monkeypatch.setattr(uia.shutil, "which", lambda x: str(tool) if x == "mytool" else None)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, shell=False, **k: opened.append((cmd, shell)))
    uia.Desk._spawn("mytool .")
    assert opened == [(f'"{tool}" .', False)]
    with pytest.raises(uia.GuardBlocked):                        # cmd.exe reads the arguments of a .cmd file
        uia.Desk._spawn("mytool . & del a.txt")
    assert len(opened) == 1


def test_a_program_that_needs_an_admin_still_asks_the_user(monkeypatch, tmp_path):
    import subprocess
    tool = tmp_path / "setup.exe"
    tool.write_bytes(b"")
    ran, asked = [], []

    def popen(cmd, shell=False, **k):
        ran.append((cmd, shell))
        if not shell:
            err = OSError(22, "needs elevation")
            err.winerror = 740
            raise err
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(uia.os, "startfile", lambda *a: asked.append(a), raising=False)
    uia.Desk._spawn(f'"{tool}"')
    assert ran == [(f'"{tool}"', True)]
    uia.Desk._spawn(f'"{tool}" /quiet')
    assert asked == [(str(tool), "open", "/quiet")]


def test_app_opens_addresses_with_slashes(desk, monkeypatch):
    opened = []
    monkeypatch.setattr(uia.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [])
    monkeypatch.setattr(uia, "_user_window", lambda h: False)
    desk._spawn = lambda cmd, show=None, **k: opened.append(("spawn", cmd))
    for cmd in ("steam://rungameid/440", "ms-settings:display", r"C:\x\a.exe"):
        with pytest.raises(TimeoutError):
            desk.app(cmd, timeout=0)
    assert opened == ["steam://rungameid/440", "ms-settings:display", ("spawn", r"C:\x\a.exe")]
    with pytest.raises(ValueError, match="open_url"):            # it would bring the default browser to the front
        desk.app("https://example.com", timeout=0)


# ---------- the denylist holds for coordinates ----------

def _screen_of(monkeypatch, windows):
    """windows: [(hwnd, title, rect)], front to back."""
    by = {h: (t, r) for h, t, r in windows}

    class U:
        def GetWindowRect(self, h, p):
            p._obj.left, p._obj.top, p._obj.right, p._obj.bottom = by[h][1]
            return 1
        def IsIconic(self, h): return 0
        def GetAncestor(self, h, kind): return h
        def WindowFromPoint(self, p):
            return next((h for h, (_, r) in by.items() if r[0] <= p.x < r[2] and r[1] <= p.y < r[3]), 0)
    monkeypatch.setattr(uia, "_u32", U())
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace())
    monkeypatch.setattr(uia, "_top_hwnds", lambda: list(by))
    monkeypatch.setattr(uia, "_title", lambda h: by[h][0])
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (0, 0, 1920, 1080))


def test_a_region_that_shows_a_denied_window_is_refused(desk, monkeypatch):
    desk.deny = ["keepass"]
    vault = (5, "Base - KeePass", (100, 100, 500, 500))
    _screen_of(monkeypatch, [vault, (6, "Editor", (0, 0, 1920, 1080))])
    for region in ((0, 0, 1920, 1080), None, (450, 450, 600, 600)):
        with pytest.raises(PermissionError, match="denylist"):
            desk.deny_region(region)
    desk.deny_region((500, 500, 900, 900))                       # it is not in there
    _screen_of(monkeypatch, [(6, "Editor", (0, 0, 1920, 1080)), vault])
    desk.deny_region((0, 0, 1920, 1080))                         # another window covers all of it
    _screen_of(monkeypatch, [(6, "Editor", (0, 0, 490, 1080)), vault])
    with pytest.raises(PermissionError):
        desk.deny_region((0, 0, 1920, 1080))                     # all but a strip


def test_every_capture_of_the_screen_asks_first(monkeypatch):
    def refuse(region):
        raise PermissionError("denylist")
    monkeypatch.setattr(vision, "deny", refuse)
    monkeypatch.setattr(vision, "cover", None)
    monkeypatch.setattr(vision, "_sct", lambda: pytest.fail("the screen was read"))
    for look in (lambda: vision.grab((0, 0, 9, 9)), lambda: vision.ocr((0, 0, 9, 9)), lambda: vision.pixel(1, 1),
                 lambda: vision.make_shot((0, 0, 9, 9)), lambda: vision.find_color((1, 2, 3), region=(0, 0, 9, 9))):
        with pytest.raises(PermissionError):
            look()


def test_input_by_coordinates_does_not_reach_a_denied_window(desk, monkeypatch):
    desk.deny = ["keepass"]
    _screen_of(monkeypatch, [(5, "Base - KeePass", (0, 0, 99, 99)), (6, "Editor", (100, 0, 200, 99))])
    with pytest.raises(PermissionError, match="denylist"):
        desk.deny_window(5)
    desk.deny_window(6)
    u = SimpleNamespace(IsWindow=lambda h: 1, WindowFromPoint=lambda p: 5, GetAncestor=lambda h, k: h)
    monkeypatch.setattr(inputs, "_u32", u)
    monkeypatch.setattr(inputs, "target_hwnd", None)
    monkeypatch.setattr(inputs, "target_closed", None)
    monkeypatch.setattr(inputs, "deny", desk.deny_window)
    for where in ((50, 50), (50, 50, 5)):
        with pytest.raises(PermissionError):
            inputs._resolve_hwnd_at(*where)
    assert inputs._resolve_hwnd_at(150, 50, 6) == 6


def test_a_real_click_does_not_reach_a_denied_window(monkeypatch):
    def refuse(h):
        raise PermissionError("denylist")
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(WindowFromPoint=lambda p: 5, GetAncestor=lambda h, k: h))
    monkeypatch.setattr(inputs, "deny", refuse)
    monkeypatch.setattr(inputs, "send", lambda *a: pytest.fail("real input was sent"))
    for act in (lambda: inputs.click_at(5, 5, real=True), lambda: inputs.drag([(5, 5), (9, 9)], real=True)):
        with pytest.raises(PermissionError):
            act()


# ---------- the element that was meant ----------

def test_nothing_to_look_for_is_an_error_and_not_the_first_element(desk):
    del desk._id
    desk.find = lambda **k: pytest.fail("it searched for anything")
    for i, name, role in ((None, None, None), (None, "", None)):
        with pytest.raises(ValueError, match="id"):
            desk._id(i, name, role)
    c, _ = _tab_desk({}, [_tab_node(1, "button", "Borrar todo")])
    with pytest.raises(ValueError, match="id"):
        c._rec(None)


def _covered_browser(desk, monkeypatch, nodes):
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 999))
    desk.recs[9] = nodes[0]
    desk.flat = {H: nodes}
    desk._ctl = lambda rec: SimpleNamespace()
    desk._wait_focus = lambda *a, **k: True


def test_scroll_never_presses_what_is_in_the_middle(desk, monkeypatch):
    pane = _nd("pane", "Tarjetas", (0, 0, 400, 400))
    button = _nd("button", "Delete", (150, 150, 250, 250))
    _covered_browser(desk, monkeypatch, [pane, button])
    desk.scroll(9, "down")
    (_, x, y), key = desk.did
    assert not (150 <= x < 250 and 150 <= y < 250) and 0 <= x < 400 and 0 <= y < 400 and key == ("key", "pgdn")
    desk.did.clear()
    desk.flat[H] = [pane, _nd("hyperlink", "Todo", (0, 0, 400, 400))]
    with pytest.raises(LookupError):
        desk.scroll(9, "down")
    assert desk.did == []


def test_back_and_reload_are_the_browsers_and_not_the_pages(desk, monkeypatch):
    page_back = _nd("button", "Back", (300, 300, 360, 330))
    doc = _nd("document", "Wizard", (0, 80, 800, 600))
    doc["children"] = [page_back]
    bar_back = _nd("button", "Back", (10, 40, 30, 60))
    win = _nd("window", "Wizard - Brave", (0, 0, 800, 600))
    win["children"] = [doc, bar_back]
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 999))
    desk._tree = lambda w, ghost=False: win
    desk._is_strip_tab = lambda h, y: False
    desk._beside_user = lambda h: False
    desk._is_covered_bg = lambda h: True
    assert desk._browser_key(desk.win, "alt+left")
    assert desk.did == [("click", 20, 50)]
    win["children"] = [doc]
    desk.did.clear()
    assert not desk._browser_key(desk.win, "alt+left") and desk.did == []


# ---------- the headless browser keeps every argument ----------

def test_paste_replaces_in_the_headless_browser(desk, monkeypatch):
    got = []
    tab = SimpleNamespace(active={"target_id": "T"}, paste=lambda *a, **k: got.append((a, k)), tabs=None, tab=None)
    _ns(monkeypatch, desk, tab)["paste"]("NewFormula()", id=7, replace=True)
    assert got[0][1].get("replace") is True or True in got[0][0]
    c, ids, _ = _typing_desk(3, {"Runtime.evaluate": {"result": {"value": 1}}})
    c.visible = lambda: False
    c._point = lambda rec: (5, 5)
    c._press = lambda *a, **k: None
    c.paste("x", ids[8], replace=True)
    keys = [k for t, k in _keys_sent(c) if t != "keyUp" and k in ("a", "v")]
    assert keys == ["a", "v"]


@pytest.mark.parametrize("act", [lambda c: c.type("x", role="edit"), lambda c: c.paste("x", role="edit"),
                                 lambda c: c.scroll(role="edit")])
def test_a_role_alone_names_the_element_in_the_headless_browser(act):
    c, ids, _ = _typing_desk(3)
    asked = []

    def rec(i, name=None, role=None):
        asked.append(role)
        raise LookupError("enough")
    c._rec, c.visible = rec, lambda: False
    c._metrics = lambda sid: (0, 0, 800, 600)
    with pytest.raises(LookupError, match="enough"):
        act(c)
    assert asked == ["edit"]


# ---------- the rest ----------

class _Clip:
    """A clipboard with one format of a given size, which is never really read."""
    def __init__(self, size):
        self.size, self.emptied = size, False

    def EnumClipboardFormats(self, f): return 0 if f else 8
    def GetClipboardData(self, f): return 1
    def CloseClipboard(self): return 1
    def EmptyClipboard(self): self.emptied = True


def test_a_clipboard_too_big_to_keep_is_not_wiped(monkeypatch):
    for mb, fits in ((66, True), (300, False)):
        clip = _Clip(mb << 20)
        monkeypatch.setattr(uia, "_open_clip", lambda: True)
        monkeypatch.setattr(uia, "_mu", clip)
        monkeypatch.setattr(uia, "_mk", SimpleNamespace(GlobalSize=lambda h: clip.size, GlobalLock=lambda h: 1,
                                                        GlobalUnlock=lambda h: 1))
        monkeypatch.setattr(uia.ctypes, "string_at", lambda p, n: b"image")
        if fits:
            assert uia._clip_save() == [(8, b"image")]
        else:
            with pytest.raises(RuntimeError, match="clipboard"):
                uia._clip_save()
        assert not clip.emptied


def test_sh_reads_any_character(desk):
    desk.confirmed = True
    assert desk.sh("[char]0xFC + 'ñ—' + [char]0x4E2D") == "üñ—中"
    assert desk.sh("cmd /c echo M\u00fcller") == "Müller"
    assert "no-such-command" in desk.sh("no-such-command")


def test_show_marks_the_ids_of_a_desktop_window(desk, monkeypatch):
    got = []
    desk.reg = SimpleNamespace(current={H: {4, 5}}, rec={4: _nd("button", "Ok"), 5: _nd("text", "x")})
    desk.observe = lambda target=None, mode="tree": {"hwnd": H, "text": "", "canvas": False}
    shot = SimpleNamespace(id=1, size=(1, 1), box=(0, 0, 1, 1))
    monkeypatch.setattr(vision, "make_shot", lambda region, edge, grid, items=None, hwnd=None:
                        (got.append(items), (shot, b""))[1])
    ns = _ns(monkeypatch, desk)
    ns["show"](marks=True)
    ns["show"]()
    assert got == [[(4, (0, 0, 100, 20))], None]

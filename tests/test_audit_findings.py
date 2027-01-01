"""Bugs found by the audit of 0.6.0. Every Windows call that would click, type or launch is faked."""
import ctypes, sys, pathlib
from types import SimpleNamespace
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
import winhands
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
    d._nodes_now = lambda h: []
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
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Edit")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "app.exe")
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


def test_a_drag_that_is_stopped_ends_outside_the_window(u32, monkeypatch):
    left = [3]

    def stop():
        left[0] -= 1
        if left[0] < 0:
            raise server.Killed("stopped")
    monkeypatch.setattr(inputs, "check", stop)
    monkeypatch.setattr(inputs, "vmove", lambda *a, **k: None)
    with pytest.raises(server.Killed):
        inputs.vdrag([(5, 5), (500, 500)], hwnd=H)
    out = 0xFFF6FFF6                                             # (-10, -10): neither a drop nor a click on what was held
    assert u32.sent[-2:] == [(0x0200, 1, out), (0x0202, 0, out)]
    monkeypatch.setattr(inputs, "check", None)
    inputs.vdrag([(5, 5), (500, 500)], hwnd=H)
    assert u32.sent[-1] == (0x0202, 0, (500, 500))               # one that ends does drop


def test_a_stopped_drag_in_the_browser_ends_outside_the_page():
    c, _ = _clickable_desk([_tab_node(7, "button", "Next")], {})
    left = [3]

    def stop():
        left[0] -= 1
        if left[0] < 0:
            raise server.Killed("stopped")
    c.stop = c.cli.stop = stop
    c.cli.handlers["Input.dispatchMouseEvent"] = lambda p, s: c.cli.stop() or {}  # the real one asks while it waits
    with pytest.raises(server.Killed):
        c.drag([(5, 5), (500, 500)])
    assert c.cli.stop is stop and c.cli.sent("Input.setInterceptDrags")[-1][0] == {"enabled": False}
    assert c.cli.mouse("mouseReleased") == [(-10, -10)]


def test_a_stop_that_comes_twice_does_not_cut_the_clean_up_of_a_drag():
    """The kill switch is a flag that the drag reads and also an exception that arrives by itself, a moment later."""
    for late in range(3):                                        # at each of the messages that clean up
        c, _ = _clickable_desk([_tab_node(7, "button", "Next")], {})
        seen, done = {"stops": 3, "after": -1}, []

        def stop():
            seen["stops"] -= 1
            if seen["stops"] < 0:
                seen["after"] = max(seen["after"], 0)
                raise server.Killed("stopped")

        def answer(kind):
            def handler(p, s):
                if seen["after"] >= 0:
                    seen["after"] += 1
                    if seen["after"] == late + 1:
                        raise server.Killed("by itself")
                done.append(p.get("type", kind))
                return {}
            return handler
        c.stop = c.cli.stop = stop
        for m in ("Input.dispatchMouseEvent", "Input.setInterceptDrags"):
            c.cli.handlers[m] = answer(m)
        with pytest.raises(server.Killed):
            c.drag([(5, 5), (500, 500)])
        assert seen["after"] > late                              # it did arrive in the clean up
        assert c.cli.stop is stop and c.cli.on_event is None     # or no later wait would hear the kill switch
        assert "mouseReleased" in done and done[-1] == "Input.setInterceptDrags"


def test_a_stopped_html5_drag_is_cancelled():
    """It goes on until it is dropped or cancelled, and the page took no other click meanwhile."""
    c, _ = _clickable_desk([_tab_node(7, "button", "Next")], {})
    moves = []

    def mouse(p, s):
        if p["type"] == "mouseMoved" and p["buttons"]:
            moves.append(1)
            if len(moves) == 3:                                  # as late as the first move after the stop
                c.cli.on_event({"method": "Input.dragIntercepted", "params": {"data": {"items": []}}})
        return {}
    c.cli.handlers["Input.dispatchMouseEvent"] = mouse

    def stop():
        if len(moves) == 2:
            raise server.Killed("stopped")
    c.stop = c.cli.stop = stop
    with pytest.raises(server.Killed):
        c.drag([(5, 5), (500, 500)])
    assert [p["type"] for p, _ in c.cli.sent("Input.dispatchDragEvent")] == ["dragCancel"]
    assert c.cli.mouse("mouseReleased") == [(-10, -10)] and c.cli.on_event is None


# ---------- what needs the user's yes ----------

def test_action_asks_like_click_does(desk):
    for what in ("invoke", "toggle", "select"):
        with pytest.raises(winhands.common.GuardBlocked):
            desk.action(1, what)
    assert desk.did == []
    desk.action(3, "invoke")
    desk.confirmed = True
    desk.action(1, "invoke")
    assert desk.did == ["invoke", "invoke"]


def test_action_that_clicks_in_a_browser_asks_too(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    with pytest.raises(winhands.common.GuardBlocked):
        desk.action(1, "expand")
    assert desk.did == []


def test_click_text_asks_before_a_risky_word(desk, monkeypatch):
    w = lambda text, x0, x1: (text, (x0, 0, x1, 20))
    row = [w("Cancelar", 0, 80), w("Eliminar", 200, 280), w("Delete", 400, 460), w("account", 468, 540)]
    monkeypatch.setattr(vision, "_ocr_raw", lambda *a, **k: ([(" ".join(t for t, _ in row), row)], (0, 0)))
    monkeypatch.setattr(inputs, "click_at", lambda *a, **k: desk.did.append(a[0]))
    ns = _ns(monkeypatch, desk)
    for text in ("Eliminar", "Elimin", "account"):               # the whole label counts, not only the words given
        with pytest.raises(winhands.common.GuardBlocked):
            ns["click_text"](text)
    assert desk.did == []
    ns["click_text"]("Cancelar")                                 # the button beside it is another label
    desk.confirmed = True
    ns["click_text"]("Elimin")
    assert desk.did == [40, 240]


def _chat(desk, monkeypatch):
    desk.win.Name = "Telegram"
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "Telegram.exe")
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Telegram")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.winapi, "_root_owner", lambda h: h, raising=False)


def test_a_line_break_in_a_chat_app_asks_like_enter(desk, monkeypatch):
    _chat(desk, monkeypatch)
    desk.recs[2]["settable"] = False
    for kw in ({}, {"id": 2}):
        with pytest.raises(winhands.common.GuardBlocked):
            desk.type("hola\n", **kw)
    assert not [x for x in desk.did if x[0] == "text"]
    desk.type("hola")
    assert ("text", "hola") in desk.did


def test_a_line_break_in_any_other_app_does_not_ask(desk):
    desk.type("a\nb")
    assert desk.did == [("text", "a\nb")]


def test_a_lone_carriage_return_does_not_send_a_chat_message(desk, monkeypatch):
    """Chromium apps get short text key by key: a \\r in it became an Enter that nobody asked about."""
    assert uia.Desk._needs_paste("hola\rmundo")
    _chat(desk, monkeypatch)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    desk._is_drop_down = lambda rec: False
    desk._require_focus = lambda *a, **k: None
    desk._write_checked = lambda rec, h, value, write: write()
    desk.paste = lambda text, **k: desk.did.append(("paste", text))
    desk.set_value(2, "a\rb")
    assert desk.did == [("paste", "a\rb")]


def test_enter_given_as_a_character_asks_too(desk, monkeypatch):
    assert winhands.common.presses_enter("\r") and winhands.common.presses_enter("ctrl+\n") and not winhands.common.presses_enter("ctrl+")


def test_the_guard_looks_at_the_window_that_gets_the_key(desk, monkeypatch):
    """A closed window's handle is ignored: the key goes to the target instead."""
    _chat(desk, monkeypatch)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda x=None, y=None, hwnd=None: H)
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Telegram" if h == H else "")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "")
    monkeypatch.setattr(inputs, "vkey", lambda spec, times=1, hwnd=None, activate=True: None)
    with pytest.raises(winhands.common.GuardBlocked):
        _ns(monkeypatch, desk)["vkey"]("enter", hwnd=99999)


def test_enter_with_spaces_in_the_shortcut_asks_too(desk, monkeypatch):
    _chat(desk, monkeypatch)
    with pytest.raises(winhands.common.GuardBlocked):
        desk.key("ctrl + enter")
    c, _ = _tab_desk({}, [], title="WhatsApp Web", url="https://web.whatsapp.com")
    with pytest.raises(winhands.common.GuardBlocked):
        c.key("ctrl + enter")


def test_a_line_break_typed_key_by_key_in_a_browser_chat_asks(desk):
    c, _ = _tab_desk({}, [], title="WhatsApp Web", url="https://web.whatsapp.com")
    with pytest.raises(winhands.common.GuardBlocked):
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
    with pytest.raises(winhands.common.GuardBlocked):
        ns[call[0]](*call[1:])
    assert sent == []
    with pytest.raises(winhands.common.GuardBlocked):
        ns["press"](spec="enter")                                # by its name too
    ns["press"]("a")
    ns["vtext"]("hola")
    desk.confirmed = True
    ns[call[0]](*call[1:])
    assert sent == ["press", "vtext", call[0]]


def test_app_asks_before_it_hands_commands_to_a_shell(desk, monkeypatch):
    ran = []
    desk._spawn = lambda cmd, show=None, **k: ran.append(cmd)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [])
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: False)
    for cmd in (r"cmd /c del /q C:\x\*.docx", "powershell -c ls", '"C:\\Windows\\System32\\cmd.exe" /c dir', "PWSH.exe -c 1",
                "mshta http://x.test/a.hta"):
        with pytest.raises(winhands.common.GuardBlocked, match="confirm=True"):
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
    monkeypatch.setattr(winhands.desk_apps.shutil, "which", lambda x: str(tool) if x == "mytool" else None)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, shell=False, **k: opened.append((cmd, shell)))
    uia.Desk._spawn("mytool .")
    assert opened == [(f'"{tool}" .', False)]
    with pytest.raises(winhands.common.GuardBlocked):                        # cmd.exe reads the arguments of a .cmd file
        uia.Desk._spawn("mytool . & del a.txt")
    assert len(opened) == 1


def test_a_script_with_shell_syntax_is_refused_before_windows_gets_the_line(monkeypatch, tmp_path):
    """Windows hands a .cmd to cmd.exe, which reads the & of its arguments, whoever starts it."""
    tool = tmp_path / "build it.cmd"
    tool.write_text("@echo off\n")
    asked = []
    wmi = SimpleNamespace(GetObject=lambda *a: asked.append(a) or pytest.fail("WMI got the line"))
    monkeypatch.setitem(sys.modules, "win32com", SimpleNamespace(client=wmi))
    monkeypatch.setitem(sys.modules, "win32com.client", wmi)
    for line in (f'"{tool}" . & del a.txt', f"{tool} . & del a.txt"):
        with pytest.raises(winhands.common.GuardBlocked):
            uia.Desk._spawn(line)
    assert asked == []


def test_a_shell_in_a_folder_with_spaces_asks_too(desk, tmp_path):
    folder = tmp_path / "Program Files" / "7"
    folder.mkdir(parents=True)
    (folder / "pwsh.exe").write_bytes(b"")
    (folder / "app.exe").write_bytes(b"")
    desk._spawn = lambda *a, **k: pytest.fail("it was launched")
    for line in (f"{folder}\\pwsh.exe -c 1", f"{folder}\\pwsh -c 1"):
        with pytest.raises(winhands.common.GuardBlocked):
            desk.app(line, timeout=0)
    assert winhands.common.split_program(f"{folder}\\app.exe  C:\\cmd x") == (f"{folder}\\app.exe", "C:\\cmd x")
    assert not winhands.common.runs_commands(f"{folder}\\app.exe C:\\cmd x")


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
    monkeypatch.setattr(winhands.desk_apps.os, "startfile", lambda *a: asked.append(a), raising=False)
    uia.Desk._spawn(f'"{tool}"')
    assert ran == [(f'"{tool}"', True)]
    uia.Desk._spawn(f'"{tool}" /quiet')
    assert asked == [(str(tool), "open", "/quiet")]


def test_a_document_with_arguments_opens_with_its_program(monkeypatch, tmp_path):
    import subprocess
    script, tool = tmp_path / "report.py", tmp_path / "tool.exe"
    script.write_text("")
    tool.write_bytes(b"")
    ran, opened = [], []
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, shell=False, **k: ran.append((cmd, shell)))
    monkeypatch.setattr(winhands.desk_apps.os, "startfile", lambda *a: opened.append(a), raising=False)
    uia.Desk._spawn(f"{script} --today & more", show=4)
    assert opened == [(str(script), "open", "--today & more", "", 4)] and ran == []   # no shell reads the &
    uia.Desk._spawn(f"{tool} --today")
    assert ran == [(f'"{tool}" --today', False)] and len(opened) == 1


def test_app_reads_the_variables_of_a_path(desk, monkeypatch, tmp_path):
    (tmp_path / "my app").mkdir()
    tool = tmp_path / "my app" / "tool.exe"
    tool.write_bytes(b"")
    ran = []
    monkeypatch.setenv("WINHANDS_T", str(tmp_path))
    monkeypatch.setenv("WINHANDS_SH", r"C:\Windows\System32\cmd.exe")
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [])
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: False)
    desk._spawn = lambda cmd, show=None, **k: ran.append(cmd)
    for cmd in (r"%WINHANDS_T%\my app\tool.exe", r"%winhands_t%\my app\tool.exe -y", r"%WINHANDS_NOT_SET%\a.exe"):
        with pytest.raises(TimeoutError):
            desk.app(cmd, timeout=0)
    assert ran == [f'"{tool}"', f"{tool} -y", r"%WINHANDS_NOT_SET%\a.exe"]
    with pytest.raises(winhands.common.GuardBlocked):                        # a shell by another name
        desk.app("%WINHANDS_SH% /c dir", timeout=0)
    desk.confirmed = True
    with pytest.raises(TimeoutError):
        desk.app("powershell -c $path = 1", timeout=0)           # that is PowerShell's own
    assert ran[3:] == ["powershell -c $path = 1"]


def test_app_opens_addresses_with_slashes(desk, monkeypatch):
    opened = []
    monkeypatch.setattr(winhands.desk_apps.os, "startfile", opened.append, raising=False)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [])
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: False)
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
    monkeypatch.setattr(winhands.winapi, "_u32", U())
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace())
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: list(by))
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: by[h][0])
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))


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


def test_a_thin_strip_of_a_denied_window_counts(desk, monkeypatch):
    desk.deny = ["keepass"]
    vault = (5, "Base - KeePass", (0, 0, 1000, 1000))
    _screen_of(monkeypatch, [(6, "Arriba", (0, 0, 1920, 507)), (7, "Abajo", (0, 519, 1920, 1080)), vault])
    with pytest.raises(PermissionError):
        desk.deny_region((0, 0, 1920, 1080))                     # a row of it is left between the two
    desk.deny_region((0, 520, 1920, 1080))
    _screen_of(monkeypatch, [(6, "Arriba", (0, 0, 1920, 507)), (7, "Abajo", (0, 507, 1920, 1080)), vault])
    desk.deny_region((0, 0, 1920, 1080))


@pytest.mark.parametrize("ex", [0x20, 0x80000])                  # click-through; layered with no opacity to read
def test_a_window_that_lets_see_through_hides_nothing(desk, monkeypatch, ex):
    desk.deny = ["keepass"]
    _screen_of(monkeypatch, [(6, "Overlay", (0, 0, 1920, 1080)), (5, "Base - KeePass", (100, 100, 500, 500))])
    desk.deny_region()
    monkeypatch.setattr(winhands.winapi._u32, "GetWindowLongW", lambda h, i: ex if (h, i) == (6, -20) else 0, raising=False)
    with pytest.raises(PermissionError):
        desk.deny_region()


def test_the_denylist_gets_the_very_pixels_of_the_capture(desk, monkeypatch):
    """Regions can have fractions: the capture rounds them."""
    asked, taken = [], []

    class Sct:
        monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

        def grab(self, box):
            taken.append((box["left"], box["top"], box["left"] + box["width"], box["top"] + box["height"]))
            raise InterruptedError
    monkeypatch.setattr(vision, "cover", None)
    monkeypatch.setattr(vision, "_sct", Sct)
    monkeypatch.setattr(vision, "deny", asked.append)
    for region in ((100.5, 20.2, 300.7, 40), (10.2, 10, 10.4, 11)):
        with pytest.raises(InterruptedError):
            vision._screen(region)
    assert asked == taken and all(isinstance(v, int) for r in asked for v in r)
    desk.deny = ["keepass"]
    _screen_of(monkeypatch, [(6, "Editor", (0, 0, 1920, 1080)), (5, "Base - KeePass", (100, 0, 500, 500))])
    monkeypatch.setattr(vision, "deny", desk.deny_region)
    with pytest.raises(InterruptedError):                        # it is covered: the capture goes on
        vision._screen((100.5, 20.2, 300.7, 40))


def test_the_invisible_border_of_a_maximized_window_does_not_count(desk, monkeypatch):
    """GetWindowRect of a maximized window reaches 8 px into the next monitor, where nothing of it is seen."""
    desk.deny = ["keepass"]
    _screen_of(monkeypatch, [(5, "Base - KeePass", (0, 0, 1920, 1040)), (6, "Escritorio", (0, 0, 3840, 1080))])
    real = winhands.winapi._u32.GetWindowRect
    monkeypatch.setattr(winhands.winapi, "_frame_rect", lambda h, r: real(h, ctypes.byref(r)))
    monkeypatch.setattr(winhands.winapi._u32, "GetWindowRect", lambda h, p: (real(h, p), setattr(p._obj, "right", 1928))[0], raising=False)
    desk.deny_region((1920, 0, 3840, 1080))
    with pytest.raises(PermissionError):
        desk.deny_region((1900, 0, 3840, 1080))


def test_a_denied_window_is_not_read_by_its_handle(monkeypatch):
    def refuse(h):
        raise PermissionError("denylist")
    monkeypatch.setattr(vision, "deny_window", refuse)
    monkeypatch.setattr(vision, "ensure_window", lambda h: pytest.fail("it was touched"))
    for look in (lambda: vision.ocr(hwnd=5), lambda: vision.make_shot(None, hwnd=5)):
        with pytest.raises(PermissionError):
            look()


def test_real_keys_and_buttons_do_not_reach_a_denied_window(monkeypatch):
    def refuse(h):
        if h == 5:
            raise PermissionError("denylist")
    sent = []
    under = [5]
    monkeypatch.setattr(inputs, "deny", refuse)
    monkeypatch.setattr(inputs, "real_input_block", lambda: None)
    monkeypatch.setattr(inputs, "touch", lambda: None)
    monkeypatch.setattr(inputs, "_mark_action", lambda: None)
    monkeypatch.setattr(inputs, "_cursor", lambda: (1, 1))
    monkeypatch.setattr(inputs, "_raw", lambda *a: sent.append(len(a)))
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(WindowFromPoint=lambda p: under[0], GetForegroundWindow=lambda: under[0]))
    down, up = inputs.key_input(0x1E), inputs.key_input(0x1E, up=True)
    press, release = (inputs.mouse_input(flags=f) for f in inputs.BTN["left"][:2])
    for i in (down, press, inputs.mouse_input(flags=0x0800, data=120)):
        with pytest.raises(PermissionError):
            inputs.send(i)
    assert sent == []
    for i in (up, release, inputs.mouse_input(5, 5, 0x0001)):     # letting go, and moving, always work
        inputs.send(i)
    under[0] = 6
    inputs.send(down)
    assert sent == [1, 1, 1, 1]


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
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 999))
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


def test_scroll_clicks_only_where_the_element_is_in_view(desk, monkeypatch):
    pane = _nd("pane", "Tarjetas", (0, -1600, 400, 400), clip_y=(100, 400))
    button = _nd("button", "Delete", (100, 200, 300, 300))
    _covered_browser(desk, monkeypatch, [pane, button])
    desk.scroll(9, "down")
    (_, x, y), _key = desk.did
    assert 100 <= y < 400 and 0 <= x < 400 and not (100 <= x < 300 and 200 <= y < 300)
    desk.did.clear()
    pane.pop("clip_y")                                           # nothing says where it is cut: the window does

    def frame(h, r):
        r.left, r.top, r.right, r.bottom = 0, 50, 400, 500
        return True
    monkeypatch.setattr(winhands.winapi, "_frame_rect", frame)
    desk.scroll(9, "down")
    assert 50 <= desk.did[0][2] < 400


def test_scroll_clicks_in_a_field_only_when_there_is_no_other_place(desk, monkeypatch):
    pane = _nd("pane", "Formulario", (0, 0, 400, 400))
    _covered_browser(desk, monkeypatch, [pane, _nd("edit", "Nota", (100, 100, 300, 300))])
    desk.scroll(9, "down")
    (_, x, y), _key = desk.did
    assert not (100 <= x < 300 and 100 <= y < 300)
    desk.did.clear()
    desk.flat[H] = [pane, _nd("edit", "Editor", (0, 0, 400, 400))]
    desk.scroll(9, "down")                                       # an editor fills it: the keys scroll that
    assert desk.did[0] == ("click", 200, 200)


def test_scroll_is_not_refused_for_what_an_inactive_tab_holds(desk, monkeypatch):
    pane = _nd("pane", "Texto", (0, 80, 400, 400))
    front = _nd("document", "Activa", (0, 80, 400, 400), focused=True)
    front["children"] = [pane]
    link = _nd("hyperlink", "Oculto", (0, 80, 400, 400))
    back = _nd("document", "Otra", (0, 80, 400, 400))
    back["children"] = [link]
    win = _nd("window", "Activa - Brave", (0, 0, 400, 400))
    win["children"] = [back, front]
    _covered_browser(desk, monkeypatch, [win, back, link, front, pane])
    desk.recs[9] = pane
    monkeypatch.setattr("winhands.tree._active_doc", lambda tree: front)
    desk.scroll(9, "down")
    assert desk.did == [("click", 200, 240), ("key", "pgdn")]


def test_back_and_reload_are_the_browsers_and_not_the_pages(desk, monkeypatch):
    page_back = _nd("button", "Back", (300, 300, 360, 330))
    doc = _nd("document", "Wizard", (0, 80, 800, 600))
    doc["children"] = [page_back]
    bar_back = _nd("button", "Back", (10, 40, 30, 60))
    win = _nd("window", "Wizard - Brave", (0, 0, 800, 600))
    win["children"] = [doc, bar_back]
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 999))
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
    down = lambda: [k for t, k in _keys_sent(c) if t != "keyUp" and k != "Control"]
    assert down() == ["a", "v"]
    c.paste("", ids[8], replace=True)                            # pasting nothing would leave the old text
    assert down()[2:] == ["a", "Delete"]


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
        monkeypatch.setattr(winhands.clipboard, "_open_clip", lambda: True)
        monkeypatch.setattr(winhands.winapi, "_mu", clip)
        monkeypatch.setattr(winhands.winapi, "_mk", SimpleNamespace(GlobalSize=lambda h: clip.size, GlobalLock=lambda h: 1,
                                                        GlobalUnlock=lambda h: 1))
        monkeypatch.setattr(uia.ctypes, "string_at", lambda p, n: b"image")
        if fits:
            assert winhands.clipboard._clip_save() == [(8, b"image")]
        else:
            with pytest.raises(RuntimeError, match="clipboard"):
                winhands.clipboard._clip_save()
        assert not clip.emptied


def test_a_big_copy_the_user_makes_during_a_paste_is_not_overwritten(monkeypatch):
    def too_big():
        raise winhands.clipboard.ClipboardTooBig("clipboard")
    monkeypatch.setattr(winhands.clipboard, "_clip_foreign", lambda ours, h=0: True)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", too_big)
    with pytest.raises(winhands.clipboard.ClipboardTooBig, match="check the field") as e:  # the caller stops before it writes again
        winhands.clipboard._clip_keep([(8, b"before")], {"ours"})
    assert "nothing was done" not in str(e.value)                # the field can be empty already


def test_sh_runs_scripts_that_must_start_with_their_own_first_line(desk):
    desk.confirmed = True
    assert desk.sh("using namespace System.IO\n[Path]::GetFileName('C:/a/b.txt')") == "b.txt"
    assert desk.sh("# a note\nparam($x = 5)\n$x + 1") == "6"


@pytest.mark.parametrize("head", ["[CmdletBinding()]\n", "<# a note\n#> <# more #>\n[OutputType([string[]])]\n# x\n"])
def test_sh_runs_scripts_with_something_before_param(desk, head):
    desk.confirmed = True
    assert desk.sh(head + "param($x = 5)\n$x + 1") == "6"


def test_sh_reads_any_character(desk):
    desk.confirmed = True
    assert desk.sh("[char]0xFC + 'ñ—' + [char]0x4E2D") == "üñ—中"
    assert desk.sh("cmd /c echo M\u00fcller") == "Müller"
    assert "no-such-command" in desk.sh("no-such-command")


def test_show_marks_the_ids_of_a_desktop_window(desk, monkeypatch):
    got = []
    desk.reg = SimpleNamespace(current={H: {4, 5}}, rec={4: _nd("button", "Ok"), 5: _nd("text", "x")})
    desk._snap = lambda w: ([], [])
    desk.observe = lambda *a, **k: pytest.fail("observe() would hide what the last action changed from the report")
    shot = SimpleNamespace(id=1, size=(1, 1), box=(0, 0, 1, 1))
    monkeypatch.setattr(vision, "make_shot", lambda region, edge, grid, items=None, hwnd=None:
                        (got.append(items), (shot, b""))[1])
    ns = _ns(monkeypatch, desk)
    ns["show"](marks=True)
    ns["show"]()
    assert got == [[(4, (0, 0, 100, 20))], None]

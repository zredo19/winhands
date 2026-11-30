import ast
import os
import sys
import pathlib
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from winhands import input_policy, inputs, memory, server, vision


def _fake_desk(**kw):
    base = {f: (lambda *a, **k: None) for f in server.DESK_HELPERS}
    base.update(
        win=None,
        hidden=set(),
        confirmed=False,
        acted=False,
        mark=lambda: None,
        target_hwnd=lambda: 0,
        is_canvas=lambda h=None: False,
        after_action=lambda acted=True, settle=1.0: f"after(acted={acted}, settle={settle})",
        route_note=lambda t0: "",
        resolve=lambda target=None: SimpleNamespace(NativeWindowHandle=777, ProcessId=1),
        _chat_guard=lambda w=None: None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _setup_exec(monkeypatch, desk=None):
    d = desk or _fake_desk()
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    monkeypatch.setattr(vision, "pending", [])
    monkeypatch.setattr(vision, "SHOTS", {})
    monkeypatch.setattr(server, "state", {
        **server.state,
        "desk": d,
        "ns": None,
        "overlay": None,
        "overlay_on": False,
        "skills_loaded": [],
    })
    monkeypatch.setattr(server.HOOKS, "start", lambda: None)
    monkeypatch.setattr(server.HOOKS, "stop", lambda: None)
    monkeypatch.setattr(inputs, "release_all", lambda: None)
    monkeypatch.setattr(inputs, "held", set())
    monkeypatch.setattr(inputs, "last", [0.0])
    monkeypatch.setattr(inputs, "slept", [0.0], raising=False)
    monkeypatch.setattr(input_policy, "_mode", "normal")
    return d


def test_rewrite_sleeps_transforms_time_sleep_and_strips_from_import():
    cases = [
        ("import time\ntime.sleep(2)\ntime.monotonic()",
         "import time\nsleep(2)\ntime.monotonic()"),
        ("import time as t\nt.sleep(0.5)",
         "import time as t\nsleep(0.5)"),
        ("from time import sleep\nsleep(3)",
         "pass\nsleep(3)"),
        ("from time import sleep, monotonic\nsleep(1)",
         "from time import monotonic\nsleep(1)"),
        ("from time import sleep as s\ns(2)",
         "s = sleep\ns(2)"),
        ("if True:\n    from time import sleep",
         "if True:\n    pass"),
        ("from pkg.time import sleep\ntime.sleep = 1",
         "from pkg.time import sleep\ntime.sleep = 1"),
    ]
    for src, expected in cases:
        got = ast.unparse(server._rewrite_sleeps(ast.parse(src)))
        assert got == expected, f"for {src!r}: got {got!r}"


def test_exec_rewrites_time_sleep_and_reports_slept_only_over_one_second(monkeypatch):
    _setup_exec(monkeypatch)
    seen = []

    def fake_sleep(secs):
        seen.append(secs)
        inputs.slept[0] += secs

    monkeypatch.setattr(inputs, "sleep", fake_sleep)
    res = server._exec("import time\ntime.sleep(0.4)", False)
    assert seen == [0.4]
    assert "slept:" not in res[0]

    res2 = server._exec("from time import sleep\nsleep(1.5)\ntime.sleep(1.5)", False)
    assert seen == [0.4, 1.5, 1.5]
    assert "slept: 3.0 s in sleep()" in res2[0]
    assert "wait_for" in res2[0] and "wait_text" in res2[0]

    # Next run resets inputs.slept[0] and does not report old sleep
    res3 = server._exec("1 + 1", False)
    assert "slept:" not in res3[0] and inputs.slept[0] == 0.0


def test_exec_acted_and_same_tick_last_input_disambiguation(monkeypatch):
    calls = []
    d = _fake_desk(after_action=lambda acted=True, settle=1.0: calls.append((acted, settle)) or "ok")
    _setup_exec(monkeypatch, d)

    # Prior run touched inputs.last[0] within the same GetTickCount64 tick
    monkeypatch.setattr(server.time, "monotonic", lambda: 100.0)
    inputs.last[0] = 100.0
    server._exec("1 + 1", False, settle=0.5)
    assert calls == [(False, 0.5)]

    # d.acted=True makes acted=True
    d.acted = True
    server._exec("1 + 1", False, settle=0.0)
    assert calls[-1] == (True, 0.0)

    # New inputs.touch() during run makes acted=True even when d.acted is False
    d.acted = False
    monkeypatch.setattr(inputs, "guard", None)
    server._exec("__import__('winhands.inputs').inputs.touch()", False, settle=2.0)
    assert calls[-1] == (True, 2.0)


def test_canvas_autoshot_changed_unchanged_pending_disabled_and_errors(monkeypatch):
    from PIL import Image as PILImage
    img = PILImage.new("RGB", (40, 30), (10, 20, 30))
    d = _fake_desk(target_hwnd=lambda: 505, is_canvas=lambda h=None: h == 505, acted=True)
    _setup_exec(monkeypatch, d)
    monkeypatch.setenv("WINHANDS_AUTOSHOT", "800")

    captures, settles, shots = [], [], []

    def fake_capture(reg=None, hwnd=None):
        captures.append((reg, hwnd))
        return img, (0, 0, 40, 30)

    def fake_settle(hwnd, base=None, timeout=1.0):
        settles.append((hwnd, base is not None, timeout))
        return img, (0, 0, 40, 30), (5, 5, 20, 20)

    def fake_image_shot(im, box, edge):
        shots.append(edge)
        s = vision.Shot(99, box, 1.0, 0, im.size)
        vision.SHOTS[99] = s
        return s, b"fakejpeg"

    monkeypatch.setattr(vision, "capture", fake_capture, raising=False)
    monkeypatch.setattr(vision, "settle", fake_settle, raising=False)
    monkeypatch.setattr(vision, "_image_shot", fake_image_shot)

    # 1. Changed pixels -> attaches auto shot and registers shot 99
    res = server._exec("1", False, settle=0.75)
    assert captures == [(None, 505)]
    assert settles == [(505, True, 0.75)]
    assert shots == [800]
    assert "auto shot 99: 40x30 of screen (0, 0, 40, 30) (click_xy(x, y, shot=99))" in res[0]
    assert len(res) == 2 and isinstance(res[1], server.Image) and 99 in vision.SHOTS

    # 2. Unchanged pixels -> (pixels unchanged), no Image
    monkeypatch.setattr(vision, "settle", lambda hwnd, base=None, timeout=1.0: (img, (0, 0, 40, 30), None),
                        raising=False)
    res_same = server._exec("1", False)
    assert "(pixels unchanged)" in res_same[0] and len(res_same) == 1

    # 3. Run already called show() -> no auto settle
    settle_calls = []
    monkeypatch.setattr(vision, "make_shot",
                        lambda *a, **k: (vision.Shot(7, (0, 0, 10, 10), 1.0, 0, (10, 10)), b"manual"))
    monkeypatch.setattr(vision, "settle",
                        lambda *a, **k: settle_calls.append(1) or (img, (0, 0, 40, 30), (0, 0, 1, 1)),
                        raising=False)
    res_manual = server._exec("show((0, 0, 10, 10))", False)
    assert settle_calls == [] and len(res_manual) == 2

    # 4. Target changed mid-run -> settle gets base=None
    hwnds = iter([505, 606])
    d.target_hwnd = lambda: next(hwnds)
    d.is_canvas = lambda h=None: h in (505, 606)
    got_base = []
    monkeypatch.setattr(vision, "settle",
                        lambda hwnd, base=None, timeout=1.0: (
                            got_base.append((hwnd, base)), (img, (0, 0, 40, 30), (0, 0, 5, 5)))[1],
                        raising=False)
    server._exec("1", False)
    assert got_base == [(606, None)]

    # 5. Exception in capture/settle is cosmetic
    d.target_hwnd = lambda: 505
    monkeypatch.setattr(vision, "capture", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cap fail")),
                        raising=False)
    monkeypatch.setattr(vision, "settle", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("settle fail")),
                        raising=False)
    res_err = server._exec("'ok'", False)
    assert "ok" in res_err[0] and "ERROR:" not in res_err[0] and len(res_err) == 1

    # 6. WINHANDS_AUTOSHOT=0 disables capture and settle completely
    monkeypatch.setenv("WINHANDS_AUTOSHOT", "0")
    cap_calls = []
    monkeypatch.setattr(vision, "capture", lambda *a, **k: cap_calls.append("cap") or (img, (0, 0, 40, 30)),
                        raising=False)
    monkeypatch.setattr(vision, "settle", lambda *a, **k: cap_calls.append("settle"), raising=False)
    server._exec("1", False)
    assert cap_calls == []

    # 7. acted=False or UserInterrupt skips settle
    monkeypatch.setenv("WINHANDS_AUTOSHOT", "1280")
    cap_calls.clear()
    d.acted = False
    server._exec("1", False)
    assert "settle" not in cap_calls
    cap_calls.clear()
    d.acted = True
    res_int = server._exec("raise __import__('winhands.server', fromlist=['UserInterrupt']).UserInterrupt('stop')",
                           False)
    assert "ERROR:" in res_int[0] and "settle" not in cap_calls


def test_wait_wrappers_target_window_in_normal_mode_only(monkeypatch):
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    d = _fake_desk(resolve=lambda target=None: SimpleNamespace(NativeWindowHandle=4321, ProcessId=1))
    ns = server._namespace(d)
    calls = []
    monkeypatch.setattr(vision, "wait_text",
                        lambda text, **k: calls.append(("wait_text", text, k)) or (1, 2), raising=False)
    monkeypatch.setattr(vision, "wait_stable",
                        lambda **k: calls.append(("wait_stable", k)) or True, raising=False)
    monkeypatch.setattr(vision, "wait_change",
                        lambda **k: calls.append(("wait_change", k)) or (0, 0, 1, 1), raising=False)

    monkeypatch.setattr(input_policy, "_mode", "normal")
    assert ns["wait_text"]("Save") == (1, 2)
    assert ns["wait_stable"]() is True
    assert ns["wait_change"]() == (0, 0, 1, 1)
    assert ns["wait_stable"](region=(10, 20, 30, 40)) is True
    assert ns["wait_text"]("Go", hwnd=999) == (1, 2)
    assert calls[0][2]["hwnd"] == 4321
    assert calls[1][1]["hwnd"] == 4321
    assert calls[2][1]["hwnd"] == 4321
    assert calls[3][1]["hwnd"] is None and calls[3][1]["region"] == (10, 20, 30, 40)
    assert calls[4][2]["hwnd"] == 999

    # Background mode passes hwnd=None without calling d.resolve()
    calls.clear()
    d.resolve = lambda *a: (_ for _ in ()).throw(AssertionError("resolve must not run in background"))
    monkeypatch.setattr(input_policy, "_mode", "background")
    ns["wait_text"]("Save")
    ns["wait_stable"]()
    ns["wait_change"]()
    assert all(c[-1]["hwnd"] is None for c in calls)


def test_enter_guard_blocks_chat_enter_in_press_hold_key_down_type_keys(monkeypatch):
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    guards, sent = [], []

    def guard(w=None):
        guards.append("guard")
        if not d.confirmed:
            raise PermissionError("chat enter blocked")

    d = _fake_desk(_chat_guard=guard)
    ns = server._namespace(d)
    monkeypatch.setattr(inputs, "press", lambda *a, **k: sent.append(("press", a)))
    monkeypatch.setattr(inputs, "hold", lambda *a, **k: sent.append(("hold", a)))
    monkeypatch.setattr(inputs, "key_down", lambda *a, **k: sent.append(("key_down", a)))
    monkeypatch.setattr(inputs, "type_keys", lambda *a, **k: sent.append(("type_keys", a)))
    monkeypatch.setattr(input_policy, "_mode", "normal")

    for fn, args in [
        (ns["press"], ("enter",)),
        (ns["press"], ("ctrl+return",)),
        (ns["press"], (0x1C,)),
        (ns["hold"], ("enter", 0.1)),
        (ns["key_down"], ("return",)),
        (ns["type_keys"], ("hi\n",)),
    ]:
        try:
            fn(*args)
            raise AssertionError(f"expected guard block for {fn.__name__}{args}")
        except PermissionError:
            pass
    assert len(guards) == 6 and sent == []

    # Non-enter keys/text never hit _chat_guard
    ns["press"]("a")
    ns["press"]("enter+a")
    ns["hold"]("w", 0.1)
    ns["key_down"]("shift")
    ns["type_keys"]("hello")
    assert len(guards) == 6 and len(sent) == 5

    # confirm=True allows Enter
    d.confirmed = True
    ns["press"]("enter")
    ns["type_keys"]("ok\n")
    assert len(guards) == 8 and len(sent) == 7

    # Background mode also runs _chat_guard on Enter shortcuts and type_keys
    monkeypatch.setattr(input_policy, "_mode", "background")
    d.confirmed = False
    for fn, args in [
        (ns["press"], ("enter",)),
        (ns["hold"], ("enter", 0.1)),
        (ns["key_down"], ("return",)),
        (ns["type_keys"], ("hi{ENTER}",)),
    ]:
        try:
            fn(*args)
            raise AssertionError(f"expected background guard block for {fn.__name__}{args}")
        except PermissionError:
            pass
    assert len(guards) == 12 and len(sent) == 7
    d.confirmed = True
    ns["press"]("enter")
    ns["type_keys"]("hi{ENTER}")
    assert len(guards) == 14 and len(sent) == 9


def test_overlay_lazy_startup_and_hot_toggle(monkeypatch):
    created = []

    class FakeOv:
        def __init__(self):
            created.append(self)
            self.ready = SimpleNamespace(wait=lambda timeout: True)
            self.hwnd = 888
            self.windows = (111, 222)
            self.calls = []
            self.locate = None

        def set_provider(self, p):
            self.calls.append(("provider", p))

        def set_state(self, s):
            self.calls.append(("state", s))

        def show(self, hwnd=0):
            self.calls.append(("show", hwnd))

        def hide(self, linger=0.0):
            self.calls.append(("hide", linger))

        def point(self, x, y):
            self.calls.append(("point", x, y))

        def click(self):
            self.calls.append(("click",))

    fake_ov_mod = SimpleNamespace(Overlay=FakeOv, provider_for=lambda n: "claude")
    monkeypatch.setitem(sys.modules, "winhands.overlay", fake_ov_mod)
    monkeypatch.setenv("WINHANDS_OVERLAY", "0")
    monkeypatch.setattr(server.mcp, "run", lambda: None)
    submitted = []
    monkeypatch.setattr(server.EXEC, "submit", lambda fn: submitted.append(fn))
    d = _fake_desk(win=SimpleNamespace(NativeWindowHandle=333))
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "overlay": None, "ns": None, "skills_loaded": []})
    monkeypatch.setattr(inputs, "on_move", None)
    monkeypatch.setattr(inputs, "on_click", None)
    monkeypatch.setattr(input_policy, "_mode", "normal")
    monkeypatch.setenv("WINHANDS_FOREGROUND", "1")  # foreground mode owns this overlay; background is the default

    # main() prewarms EXEC even with WINHANDS_OVERLAY=0 and creates no Overlay
    server.main()
    assert len(submitted) == 1
    assert created == [] and not server.state["overlay_on"]

    # _overlay_on does nothing while overlay_on is False
    server._overlay_on(d)
    assert created == []

    # overlay(True) lazily constructs Overlay, hides its windows from UIA, registers callbacks, and shows it
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    ns = server._namespace(d)
    assert ns["overlay"](True) is True
    assert len(created) == 1
    ov = created[0]
    assert {111, 222}.issubset(d.hidden)
    assert ("show", 333) in ov.calls
    inputs.on_move(10, 20)
    inputs.on_click("left")
    assert ("point", 10, 20) in ov.calls and ("click",) in ov.calls

    # overlay(False) hides it and stops _overlay_on / _overlay_end / callbacks from showing it
    assert ns["overlay"](False) is False
    assert ov.calls[-1] == ("hide", 0)
    ov.calls.clear()
    server._overlay_on(d)
    server._overlay_end(ov, stopped=False, done=False)
    inputs.on_move(30, 40)
    assert all(c[0] == "hide" for c in ov.calls) and ("state", "acting") not in ov.calls

    # overlay(True) again reuses live ov and shows it again
    assert ns["overlay"](True) is True
    assert len(created) == 1 and ("show", 333) in ov.calls


def test_run_tool_forwards_settle_and_lazy_overlay_on_default_env(monkeypatch):
    submitted = []
    monkeypatch.setattr(server, "_tint", lambda ctx: None)
    monkeypatch.setattr(server, "_submit", lambda fn, *a, **k: submitted.append((fn, a, k)) or ["ok"])
    assert server.run("1+1", timeout=10, confirm=True, settle=0) == ["ok"]
    assert submitted == [(server._exec, ("1+1", True, 0), {"timeout": 10})]

    # Default WINHANDS_OVERLAY=1 defers Overlay() until _overlay_on / inputs callback
    created = []

    class FakeOv:
        def __init__(self):
            created.append(self)
            self.ready = SimpleNamespace(wait=lambda timeout: True)
            self.hwnd = 99
            self.windows = (12,)
            self.calls = []
            self.locate = None

        def set_provider(self, p):
            pass

        def set_state(self, s):
            self.calls.append(("state", s))

        def show(self, hwnd=0):
            self.calls.append(("show", hwnd))

        def point(self, x, y):
            self.calls.append(("point", x, y))

        def click(self):
            pass

    fake_ov_mod = SimpleNamespace(Overlay=FakeOv, provider_for=lambda n: "claude")
    monkeypatch.setitem(sys.modules, "winhands.overlay", fake_ov_mod)
    monkeypatch.setenv("WINHANDS_OVERLAY", "1")
    monkeypatch.setattr(server.mcp, "run", lambda: None)
    monkeypatch.setattr(server.EXEC, "submit", lambda fn: None)
    monkeypatch.setattr(server, "state", {**server.state, "desk": _fake_desk(), "overlay": None})
    monkeypatch.setattr(inputs, "on_move", None)
    monkeypatch.setattr(inputs, "on_click", None)
    monkeypatch.setattr(input_policy, "_mode", "normal")
    monkeypatch.setenv("WINHANDS_FOREGROUND", "1")
    server.main()
    assert created == [] and server.state["overlay_on"] is True
    inputs.on_move(5, 6)
    assert len(created) == 1 and created[0].calls == [("point", 5, 6)]


def test_winhands_deny_env_and_docstring_budget(monkeypatch):
    monkeypatch.setenv("WINHANDS_DENY", "Secret App, ,Vault")
    deny = server._deny_list()
    assert "Secret App" in deny and "Vault" in deny and "" not in deny

    total = len(server.observe.__doc__) + len(server.run.__doc__)
    assert total <= 3450, f"tool docstrings too long: {total} chars"
    assert os.environ.get("OPENBLAS_NUM_THREADS") == "1"


def test_background_exec_preserves_session_on_recoverable_errors_and_closes_on_fatal(monkeypatch):
    from winhands import background_mode
    from winhands.background import BackgroundPauseFailed, BackgroundProtocolError

    d = _fake_desk()
    _setup_exec(monkeypatch, d)
    monkeypatch.setattr(input_policy, "_mode", "background")

    closed, poisoned = [], []
    session = SimpleNamespace(_failed=False, state="ACTIVE")
    host = SimpleNamespace(_closed=False, _failure=None, _child=None, _poison=lambda msg: poisoned.append(msg))
    monkeypatch.setattr(background_mode, "_state", {
        **background_mode._state,
        "host": host,
        "sessions": {"123": session},
        "current": "123",
    })
    monkeypatch.setattr(background_mode, "input_status", lambda: {"mode": "background", "target": "123", "state": "ACTIVE"})
    monkeypatch.setattr(background_mode, "input_close", lambda: (closed.append("closed"), input_policy._disarm()))

    # 1. Recoverable UI/Python errors must keep the background session alive
    for exc_code in (
        "raise LookupError('element not found')",
        "raise ValueError('bad arg')",
        "raise PermissionError('denylist')",
        "raise TimeoutError('wait timeout')",
        "raise __import__('winhands.input_policy', fromlist=['BackgroundBlockedError']).BackgroundBlockedError('blocked')",
    ):
        res = server._exec(exc_code, False)
        assert "ERROR:" in res[0]
        assert closed == [] and poisoned == []
        assert input_policy._mode == "background"

    # 2. Protocol / pause failure closes session
    for fatal_cls in (BackgroundProtocolError, BackgroundPauseFailed):
        closed.clear()
        monkeypatch.setattr(input_policy, "_mode", "background")
        server.state["ns"] = {"Fatal": fatal_cls}
        res = server._exec("raise Fatal('channel lost')", False)
        assert "ERROR:" in res[0] and closed == ["closed"]

    # 3. Failed session closes session
    closed.clear()
    monkeypatch.setattr(input_policy, "_mode", "background")
    session._failed = True
    res = server._exec("raise RuntimeError('post-fail')", False)
    assert "ERROR:" in res[0] and closed == ["closed"]
    session._failed = False

    # 4. Dead native host closes session
    closed.clear()
    monkeypatch.setattr(input_policy, "_mode", "background")
    host._closed = True
    res = server._exec("raise RuntimeError('host gone')", False)
    assert "ERROR:" in res[0] and closed == ["closed"]
    host._closed = False

    # 5. BaseException interrupt (Killed) poisons host and closes session
    closed.clear()
    poisoned.clear()
    monkeypatch.setattr(input_policy, "_mode", "background")
    server.state["ns"] = {"Killed": server.Killed}
    res = server._exec("raise Killed('ctrl+alt+q')", False)
    assert "ERROR:" in res[0] and len(poisoned) == 1 and closed == ["closed"]


def test_background_done_then_reattach_and_pinned_diff_and_settle_zero_sleep_note(monkeypatch):
    from winhands import background_actions, background_mode

    diffs = []
    d = _fake_desk(after_action_bg=lambda acted=True, settle=1.0: diffs.append((acted, settle)) or "window \"Brave\"\n+ 9 button \"Saved\"")
    _setup_exec(monkeypatch, d)
    monkeypatch.setattr(input_policy, "_mode", "background")

    events = []
    session = SimpleNamespace(_failed=False, state="ACTIVE")
    host = SimpleNamespace(_closed=False, _failure=None, _child=None)
    bg_state = {**background_mode._state, "host": host, "sessions": {"123": session}, "current": "123"}
    monkeypatch.setattr(background_mode, "_state", bg_state)
    monkeypatch.setattr(background_mode, "input_status", lambda: {"mode": "background" if bg_state["sessions"] else "background-idle", "target": bg_state["current"]})

    def fake_input_mode(mode, targets=None):
        events.append(("input_mode", mode))
        if mode == "normal":
            bg_state["sessions"] = {}
            bg_state["current"] = None
        else:
            bg_state["sessions"] = {"123": session}
            bg_state["current"] = "123"
            background_mode._clear_server_done()
        return background_mode.input_status()

    monkeypatch.setattr(background_mode, "input_mode", fake_input_mode)
    d.background = lambda target=None: fake_input_mode("background", targets=[target])

    # 1. done() followed by background(123) in the same run restarts cleanly and stays active after _exec returns
    res = server._exec("done(); background(123)", False, settle=0)
    assert events == [("input_mode", "normal"), ("input_mode", "background")]
    assert bg_state["current"] == "123" and server.state["done"] is False
    assert "target=123" in res[0]

    # 2. Virtual action + settle > 0 appends pinned background UI diff
    def fake_move(x, y):
        background_actions._last_action[0] = server.time.monotonic() + 1.0

    monkeypatch.setattr(inputs, "move", fake_move)
    server.state["ns"] = None
    res2 = server._exec("move(10, 20)", False, settle=0.5)
    assert diffs == [(True, 0.5)]
    assert '+ 9 button "Saved"' in res2[0]

    # 3. settle=0 suppresses the "run() already waits for the UI to settle" nag even after sleeping
    monkeypatch.setattr(inputs, "sleep", lambda s: inputs.slept.__setitem__(0, inputs.slept[0] + s))
    server.state["ns"] = None
    res3 = server._exec("sleep(2.0)", False, settle=0)
    assert "slept:" not in res3[0]


def test_antigravity_provider_skips_unsolicited_offloaded_autoshot_and_browser_auto_shot(monkeypatch):
    monkeypatch.delenv("WINHANDS_AUTOSHOT", raising=False)
    monkeypatch.delenv("WINHANDS_PROVIDER", raising=False)
    d = _fake_desk(
        target_hwnd=lambda: 505,
        is_canvas=lambda h=None: True,
        acted=True,
        observe=lambda t, m: {"text": 'window "WhatsApp - Google Chrome"\n1 window', "canvas": True, "hwnd": 505,
                              "rect": (0, 0, 800, 600), "exe": "chrome.exe"},
    )
    _setup_exec(monkeypatch, d)
    server.state["provider"] = "antigravity"
    server.state["seen"] = {"chrome.exe", "mspaint.exe"}

    monkeypatch.setattr(vision, "settle",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("antigravity must skip unsolicited autoshot settle")),
                        raising=False)
    res = server._exec("1", False, settle=0.5)
    assert len(res) == 1 and not any(isinstance(x, server.Image) for x in res)

    # Browser auto-observe in antigravity skips unsolicited offloaded screenshot, while Paint keeps it
    monkeypatch.setattr(vision, "make_shot",
                        lambda *a, **k: (vision.Shot(1, (0, 0, 800, 600), 1.0, 0, (800, 600)), b"paintjpeg"))
    obs_browser = server._observe("Chrome", "auto", None, False, False, 4, 0.25, 1280)
    assert len(obs_browser) == 1 and "WhatsApp" in obs_browser[0]

    d.observe = lambda t, m: {"text": 'window "Paint"\n1 window', "canvas": True, "hwnd": 505,
                              "rect": (0, 0, 800, 600), "exe": "mspaint.exe"}
    obs_paint = server._observe("Paint", "auto", None, False, False, 4, 0.25, 1280)
    assert len(obs_paint) == 3 and isinstance(obs_paint[-1], server.Image)


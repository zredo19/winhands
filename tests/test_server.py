import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import winhands
from winhands import server


def test_run_observe_prints_and_returns_text():
    said = []

    class D:
        def observe(self, target=None, mode="tree"):
            return {"text": f"tree {target} {mode}"}
    out = server._echoing_observe(D(), said.append)(5, "diff")
    assert out == "tree 5 diff" and said == ["tree 5 diff"]
    assert isinstance(out, server.Echoed)


def test_echo_last_skips_values_already_printed():
    said = []
    for v in (server.Echoed("seen"), None, "s", 3):
        server._echo_last(v, said.append)
    assert said == ["s", "3"]


def test_show_accepts_region_keyword(monkeypatch):
    from winhands import uia, vision, memory
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    monkeypatch.setattr(vision, "pending", [])
    calls = []

    class Shot:
        id, size, box = 1, (10, 10), (0, 0, 10, 10)
    monkeypatch.setattr(vision, "make_shot", lambda region, edge, grid, items=None, hwnd=None:
                        (calls.append((region, hwnd)), (Shot(), b"jpeg"))[1])
    ns = server._namespace(object.__new__(uia.Desk))
    assert ns["show"](region=(1, 2, 3, 4)) == 1
    assert ns["show"]((5, 6, 7, 8)) == 1                       # positional keeps working
    assert calls == [((1, 2, 3, 4), None), ((5, 6, 7, 8), None)]


class _Ov:
    def __init__(self):
        self.calls = []

    def set_state(self, s):
        self.calls.append(("state", s))

    def hide(self, linger=0.0):
        self.calls.append(("hide", linger))


def test_overlay_is_acting_while_a_run_acts():
    ov = _Ov()
    server._overlay_state(ov, "acting")
    assert ov.calls == [("state", "acting")]
    server._overlay_state(None, "acting")                      # no overlay: silently nothing


def test_run_end_thinks_while_lingering_hides_when_done_and_stops_on_abort():
    ov = _Ov()
    server._overlay_end(ov, stopped=False, done=False)
    assert ov.calls == [("state", "thinking"), ("hide", server.LINGER)]
    ov.calls.clear()
    server._overlay_end(ov, stopped=False, done=True)
    assert ov.calls == [("hide", 0.5)]                         # done: overlay drops cleanly right away
    ov.calls.clear()
    server._overlay_end(ov, stopped=True, done=False)          # Ctrl+Alt+Q / user took over: the overlay runs its own stop sequence
    assert ov.calls == [("state", "stopped")]
    server._overlay_end(None, stopped=True, done=False)


def test_overlay_failures_are_cosmetic():
    class Bad(_Ov):
        def set_state(self, s):
            raise OSError("window gone")
    server._overlay_state(Bad(), "acting")
    server._overlay_end(Bad(), stopped=False, done=False)


def test_overlay_false_silences_the_overlay_for_the_session(monkeypatch):
    from winhands import server
    calls = []

    class Ov:
        def hide(self, linger=0.0):
            calls.append(("hide", linger))

        def set_state(self, s):
            calls.append(("state", s))
    monkeypatch.setattr(server, "state", {**server.state, "overlay": Ov(), "overlay_off": False})
    assert server._ov() is server.state["overlay"]
    server.state["overlay_off"] = True
    assert server._ov() is None
    server._overlay_end(server._ov(), False, False)  # a run ending in silent mode touches nothing
    assert calls == []


class _FakeU32:
    """user32 for _cursor_visible: `top` is the root window under every point, owner maps root -> root owner."""
    def __init__(self, top, iconic=(), owner=None):
        self.top, self.iconic, self.owner = top, set(iconic), owner or {}

    def IsWindow(self, h):
        return bool(h)

    def IsIconic(self, h):
        return h in self.iconic

    def WindowFromPoint(self, pt):
        return self.top

    def GetAncestor(self, h, flag):
        return self.owner.get(h, h) if flag == 3 else h


def _gate(monkeypatch, fake, target, virtual=True, consent=False):
    from winhands import inputs
    monkeypatch.setattr(server, "_u32", fake)
    monkeypatch.setattr(inputs, "virtual", virtual)
    monkeypatch.setattr(inputs, "consent", consent)
    monkeypatch.setitem(server.state, "overlay_off", False)
    monkeypatch.setitem(server.state, "cursor_hwnd", target)
    return server._cursor_visible((500, 400))


def test_cursor_shows_only_where_the_user_sees_the_agents_window(monkeypatch):
    assert _gate(monkeypatch, _FakeU32(top=10), target=10)                        # agent's window in view
    assert not _gate(monkeypatch, _FakeU32(top=99), target=10)                    # the user's video covers it
    assert not _gate(monkeypatch, _FakeU32(top=10, iconic={10}), target=10)       # minimized / parked
    assert not _gate(monkeypatch, _FakeU32(top=10), target=0)                     # no target yet
    assert _gate(monkeypatch, _FakeU32(top=20, owner={20: 10}), target=10)       # its own menu or dialog


def test_cursor_follows_real_input_and_an_ok_to_take_the_screen(monkeypatch):
    assert _gate(monkeypatch, _FakeU32(top=99), target=10, virtual=False)         # the real cursor is there anyway
    assert _gate(monkeypatch, _FakeU32(top=99), target=10, consent=True)


def test_cursor_gate_is_off_with_the_overlay_and_without_a_position(monkeypatch):
    _gate(monkeypatch, _FakeU32(top=10), target=10)
    assert not server._cursor_visible(None)
    monkeypatch.setitem(server.state, "overlay_off", True)
    assert not server._cursor_visible((1, 1))


def test_overlay_hides_the_cursor_the_gate_refuses():
    from winhands import overlay
    ov = overlay.Overlay.__new__(overlay.Overlay)
    ov.pos, ov.cursor_only, ov.visible, ov.active = (5, 5), True, True, True
    hidden, shown, cur_hidden = [], [], []
    ov._hide = lambda: hidden.append(1)
    ov._show = lambda h: shown.append(h)
    ov._hide_cursor = lambda: cur_hidden.append(1)
    ov.gate = lambda pos: False
    ov._moved()
    assert hidden and cur_hidden and not shown
    ov.gate = lambda pos: 1 / 0          # a failing gate draws nothing over the user's screen
    assert ov._may_show() is False
    ov.gate = None
    assert ov._may_show() is True


def test_quiet_overlay_still_hides_side_by_side_cursor_at_run_end(monkeypatch):
    ov = _Ov()
    monkeypatch.setattr(server, "state", {**server.state, "overlay": ov, "overlay_off": False, "overlay_quiet": True})
    assert server._ov() is None
    assert server._ov_raw() is ov
    # Quiet mode hides directly without mutating banner/stop state (which would poison the next cursor-only show)
    server._overlay_end(server._ov_raw(), stopped=False, done=False)
    server._overlay_end(server._ov_raw(), stopped=False, done=True)
    server._overlay_end(server._ov_raw(), stopped=True, done=False)
    assert ov.calls == [("hide", server.LINGER), ("hide", 1.0), ("hide", 0)]
    ov.calls.clear()
    server.state["overlay_off"] = True
    assert server._ov_raw() is None
    server._overlay_end(server._ov_raw(), stopped=False, done=True)
    assert ov.calls == []


def test_run_observe_quiet_and_tail_preserving_clip():
    said = []

    class D:
        def observe(self, target=None, mode="tree"):
            return {"text": f"tree {target} {mode}"}
    q = server._echoing_observe(D(), said.append)(5, "tree", quiet=True)
    assert q == "tree 5 tree" and said == [] and not isinstance(q, server.Echoed)
    assert server._clip_run_output("short", cap=20) == "short"
    big = "TREE_START " + ("x" * 200) + " FILTERED_END"
    clipped = server._clip_run_output(big, cap=60, head=25)
    assert clipped.startswith("TREE_START") and clipped.endswith("FILTERED_END")
    assert "chars cut" in clipped


def test_wants_screen_only_grants_screen_consent_for_foreground_calls():
    import ast
    # Risky background clicks with confirm=True MUST keep FocusGuard armed (not take the screen)
    assert not server._wants_screen(ast.parse('click(77)'))
    assert not server._wants_screen(ast.parse('click(name="Enviar"); sleep(1)'))
    assert not server._wants_screen(ast.parse('type("hola", enter=True)'))
    assert not server._wants_screen(ast.parse('click_xy(100, 200, shot=1, real=False)'))
    assert not server._wants_screen(ast.parse('sh("dir")'))
    # Explicit screen/hardware calls WITH confirm=True are granted screen consent
    assert server._wants_screen(ast.parse('focus(1705860)'))
    assert server._wants_screen(ast.parse('click_xy(100, 200, shot=1, real=True)'))
    assert server._wants_screen(ast.parse('hold("w", 1.0)'))
    assert server._wants_screen(ast.parse('app("notepad.exe")'))
    assert not server._wants_screen(ast.parse('app("notepad.exe", background=True)'))


def test_tint_colors_overlay_even_in_quiet_background_mode(monkeypatch):
    from types import SimpleNamespace
    provs = []
    ov = SimpleNamespace(set_provider=provs.append)
    monkeypatch.setattr(server, "state", {**server.state, "overlay": ov, "overlay_quiet": True, "overlay_off": False})
    ctx = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name="antigravity-cli"))))
    server._tint(ctx)
    assert provs == ["antigravity"]


def test_cursor_visible_returns_false_for_ghosted_window(monkeypatch):
    from types import SimpleNamespace
    d = SimpleNamespace(ghosts={10: object()})
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cursor_hwnd": 10, "overlay_off": False})
    monkeypatch.setattr(server.inputs, "consent", False)
    monkeypatch.setattr(server.inputs, "virtual", True)
    monkeypatch.setattr(server._u32, "IsWindow", lambda h: 1)
    monkeypatch.setattr(server._u32, "IsIconic", lambda h: 0)
    monkeypatch.setattr(server._u32, "WindowFromPoint", lambda pt: 10)
    monkeypatch.setattr(server._u32, "GetAncestor", lambda h, f: h)
    assert server._cursor_visible((1919, 300)) is False
    d.ghosts.clear()
    assert server._cursor_visible((500, 300)) is True


def test_exec_and_observe_always_release_window_locks(monkeypatch):
    from types import SimpleNamespace
    unlocks = []

    class FakeDesk:
        win = None
        detached = {}
        ghosts = {}
        confirmed = False
        done_flag = False
        def mark(self): pass
        def after_action(self): return "(no UI action)"
        def release_ghosts(self): pass
        def route_note(self, t0): return ""
        def unlock_windows(self, clear_claims=False): unlocks.append(clear_claims)
        def windows(self): return "hwnd=1"

    d = FakeDesk()
    monkeypatch.setattr(server, "state", {
        **server.state, "desk": d, "cdp": None, "ns": None, "overlay": None,
        "overlay_off": True, "overlay_quiet": True, "seen": set(),
    })
    monkeypatch.setattr(server, "FOCUS", SimpleNamespace(arm=lambda *a, **k: None, disarm=lambda *a, **k: None))
    monkeypatch.setattr(server, "HOOKS", SimpleNamespace(start=lambda **k: None, stop=lambda: None))
    monkeypatch.setattr(server, "_namespace", lambda desk, cdp=None: {"done": lambda: server.state.__setitem__("done", True)})

    server._observe(None, "windows", None, False, False, 4, 0.25, 1280)
    assert unlocks == [False]

    server._exec("x = 1", confirm=False)
    assert unlocks == [False, False]

    server._exec("done()", confirm=False)
    assert unlocks == [False, False, True]

    for code in ("import sys; sys.exit()", "raise KeyboardInterrupt"):  # must never reach the server
        assert "ERROR: " in server._exec(code, confirm=False)[0]
    server._exec("raise RuntimeError('boom')", confirm=False)
    assert unlocks == [False, False, True, False, False, False]


def test_run_ocr_and_find_text_default_to_target_window_hwnd(monkeypatch):
    from types import SimpleNamespace
    seen = []

    class FakeDesk:
        win = SimpleNamespace(NativeWindowHandle=1509376)
        def resolve(self, target=None): return self.win
        def __getattr__(self, name): return lambda *a, **k: None

    monkeypatch.setattr(server.vision, "ocr", lambda region=None, scale=None, lang=None, hwnd=None, pixel=False: seen.append(("ocr", region, hwnd)))
    monkeypatch.setattr(server.vision, "find_text", lambda text, region=None, scale=None, hwnd=None, pixel=False: seen.append(("find_text", text, region, hwnd)))
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    ns = server._namespace(FakeDesk(), c=None)

    ns["ocr"]()
    ns["find_text"]("RTX 5060")
    ns["ocr"](region=(0, 0, 100, 100))
    ns["ocr"](hwnd=0)
    assert seen == [
        ("ocr", None, 1509376),
        ("find_text", "RTX 5060", None, 1509376),
        ("ocr", (0, 0, 100, 100), None),
        ("ocr", None, 0),
    ]


def test_click_xy_tracks_window_relocation_and_routes_upload_to_desk(monkeypatch):
    from types import SimpleNamespace
    clicks, uploads = [], []

    class FakeDesk:
        acted = False
        def ensure_ghost(self, h): return True
        def _reset_wake(self, h=None): pass
        def upload(self, paths, id=None, name=None, role=None, timeout=8.0):
            uploads.append((paths, id, name, role))
            return "uploaded 1 file(s): a.mp4"
        def __getattr__(self, name): return lambda *a, **k: None

    # Shot taken in Ghost Mode (-3839, 0, -1919, 1040); window later summoned to (0, 0, 1920, 1040)
    shot = server.vision.Shot(99, (-3839, 0, -1919, 1040), 1.5, 0, (1280, 693), "screen", hwnd=329678)
    monkeypatch.setitem(server.vision.SHOTS, 99, shot)
    monkeypatch.setattr(server.inputs, "virtual", True)
    monkeypatch.setattr(server.inputs, "vclick_at", lambda x, y, btn, cnt, hwnd=None: clicks.append((x, y, hwnd)))
    monkeypatch.setattr(server, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1 if h == 329678 else 0,
        GetWindowRect=lambda h, r: (setattr(r._obj, "left", 0), setattr(r._obj, "top", 0),
                                    setattr(r._obj, "right", 1920), setattr(r._obj, "bottom", 1040), 1)[-1],
    ))
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    ns = server._namespace(FakeDesk(), c=SimpleNamespace(active=None, tabs=None, tab=None, new_tab=None,
                                                         close_tab=None, navigate=None, reload=None, back=None,
                                                         forward=None, js=None, hover=None, dialog=None))

    sx, sy = ns["click_xy"](100, 100, shot=99)
    # 100 * 1.5 = 150 relative to window left/top -> shifted from (-3689, 150) to (150, 150) on hwnd=329678!
    assert (sx, sy) == (150, 150) and clicks == [(150, 150, 329678)]

    assert "a.mp4" in ns["upload"]("a.mp4", id=464)
    assert uploads == [("a.mp4", 464, None, None)]


def test_route_wait_for_allows_role_without_name(monkeypatch):
    from types import SimpleNamespace
    seen = []

    class FakeDesk:
        def wait_for(self, name=None, role=None, timeout=5.0):
            seen.append(("desk", name, role, timeout))
            return 169
        def __getattr__(self, name): return lambda *a, **k: None

    class FakeCDP:
        active = None
        def wait_for(self, name=None, role=None, timeout=10.0):
            seen.append(("cdp", name, role, timeout))
            return 7
        def __getattr__(self, name): return lambda *a, **k: None

    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    c = FakeCDP()
    ns = server._namespace(FakeDesk(), c=c)
    assert ns["wait_for"](role="document", timeout=2.0) == 169
    c.active = {"target_id": "t1"}
    assert ns["wait_for"](role="document", timeout=3.0) == 7
    assert seen == [("desk", None, "document", 2.0), ("cdp", None, "document", 3.0)]


def test_window_visible_gate_blocks_ghosts_cdp_and_silent_mode(monkeypatch):
    from types import SimpleNamespace
    d = SimpleNamespace(ghosts={10: object()})
    c = SimpleNamespace(active=None)
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": c, "overlay_off": False})
    assert server._window_visible_gate(20) is True
    assert server._window_visible_gate(10) is False
    assert server._window_visible_gate(0) is False
    c.active = {"target_id": "t1"}
    assert server._window_visible_gate(20) is False
    c.active = None
    server.state["overlay_off"] = True
    assert server._window_visible_gate(20) is False


def test_unpark_picked_drops_detached_and_notifies_overlay(monkeypatch):
    from types import SimpleNamespace
    events = []
    d = SimpleNamespace(ghosts={55: object()}, detached={55: {"orig": 1}}, _driven_hwnds={55},
                        unghost=lambda h, minimize=False: events.append(("unghost", h, minimize)))
    ov = SimpleNamespace(notify_visibility=lambda: events.append(("notify",)))
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "overlay": ov, "overlay_off": False})
    server._unpark_picked(55)
    assert 55 not in d.detached and 55 not in d._driven_hwnds
    assert events == [("unghost", 55, False), ("notify",)]


def test_ghost_minimized_ignores_idle_observe_and_done_tasks(monkeypatch):
    import threading
    from types import SimpleNamespace
    ghosted = []
    d = SimpleNamespace(
        _is_internal_min=lambda h: False,
        _glock=lambda: threading.RLock(),
        ensure_ghost=lambda h: ghosted.append(h),
    )
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "done": False, "task_active": False, "overlay": None})
    monkeypatch.setattr(server._u32, "IsWindow", lambda h: 1)
    monkeypatch.setattr(server._u32, "IsIconic", lambda h: 1)
    server._ghost_minimized(77)
    assert ghosted == []
    server.state["task_active"] = True
    server._ghost_minimized(77)
    assert ghosted == [77]


def test_a_parked_window_minimized_after_the_task_opens_in_its_place(monkeypatch):
    import threading
    from types import SimpleNamespace
    back = []
    d = SimpleNamespace(_is_internal_min=lambda h: False, _glock=threading.RLock, ghosts={77: None},
                        ensure_ghost=lambda h: back.append("parked"), put_away=back.append)
    monkeypatch.setattr(server._u32, "IsWindow", lambda h: 1)
    monkeypatch.setattr(server._u32, "IsIconic", lambda h: 1)
    for rest in ({"done": True, "task_active": True}, {"done": False, "task_active": False}):
        monkeypatch.setattr(server, "state", {**server.state, "desk": d, "overlay": None, **rest})
        server._ghost_minimized(77)
        server._ghost_minimized(78)                              # not one of ours
    assert back == [77, 77]


def test_a_sliver_of_a_parked_window_that_the_user_picked_comes_to_the_screen(monkeypatch):
    from types import SimpleNamespace
    did = []
    d = SimpleNamespace(ghosts={5: None}, show_on_screen=lambda h: did.append(("show", h)))
    monkeypatch.setattr(server, "state", {**server.state, "desk": d})
    monkeypatch.setattr(server, "_unpark_picked", lambda h: did.append(("unpark", h)))
    server._show_stray(5)
    server._show_stray(6)
    assert did == [("unpark", 5), ("show", 6)]


def test_route_copy_delegates_target_to_cdp_copy(monkeypatch):
    from types import SimpleNamespace
    seen = []

    class FakeDesk:
        def __getattr__(self, name): return lambda *a, **k: None

    class FakeCDP:
        active = {"target_id": "t1"}
        def copy(self, id=None, name=None, role=None):
            seen.append((id, name, role))
            return "copied-text"
        def __getattr__(self, name): return lambda *a, **k: None

    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    ns = server._namespace(FakeDesk(), c=FakeCDP())
    assert ns["copy"](id=42, role="edit") == "copied-text"
    assert seen == [(42, None, "edit")]


def test_unpark_picked_and_keep_bg_awake_manage_awake_bg_and_occlusion_keeper(monkeypatch):
    import threading
    from types import SimpleNamespace

    events = []

    class FakeOcc:
        active = True

        def release(self):
            self.active = False
            events.append("occ.release")

    d = SimpleNamespace(
        ghosts={},
        detached={},
        _driven_hwnds={44},
        _awake_bg={44},
        _glock=lambda: threading.RLock(),
        _unpark=lambda h: events.append(("unpark", h)),
        parker=SimpleNamespace(stop=lambda: events.append("parker.stop")),
        occlusion=FakeOcc(),
        keep_awake=lambda h: events.append(("keep_awake", h)) or True,
    )
    ov = SimpleNamespace(notify_visibility=lambda: events.append("notify"))
    monkeypatch.setattr(server, "state", {
        **server.state, "desk": d, "overlay": ov, "overlay_off": False, "done": False, "task_active": True,
    })

    # Summoning an in-place awake-bg window clears _awake_bg, unparks its dialogs, stops parker, and releases occlusion
    server._unpark_picked(44)
    assert 44 not in d._awake_bg and 44 not in d._driven_hwnds
    assert events == [("unpark", 44), "parker.stop", "occ.release", "notify"]

    # Switching away from a driven Chromium window during an active task calls d.keep_awake(h)
    events.clear()
    server._keep_bg_awake(44)
    assert events == [("keep_awake", 44), "notify"]

    # Ignored once task is done
    events.clear()
    server.state["done"] = True
    server._keep_bg_awake(44)
    assert events == []


def test_click_text_passes_resolved_hwnd_to_click_at(monkeypatch):
    from types import SimpleNamespace

    clicked = []
    d = SimpleNamespace(
        resolve=lambda: SimpleNamespace(NativeWindowHandle=777), _target_there=lambda: None,
        **{m: (lambda *a, **k: None) for m in server.DESK_HELPERS},
    )
    monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None})
    monkeypatch.setattr(server.vision, "find_text", lambda text, region=None, hwnd=None, **k: (120, 240) if hwnd == 777 else None)
    monkeypatch.setattr(server.inputs, "click_at", lambda x, y, btn="left", count=1, **kw: clicked.append((x, y, btn, count, kw)))
    ns = server._namespace(d, None)
    assert ns["click_text"]("Buscar") == (120, 240)
    assert clicked == [(120, 240, "left", 1, {"hwnd": 777})]


def test_submit_uses_baseexception_run_timeout_and_never_raises_raw_fut_timeout(monkeypatch):
    from concurrent.futures import TimeoutError as FutTimeout
    import pytest

    # 1. RunTimeout inherits from BaseException (cannot be swallowed by `except Exception:`)
    assert issubclass(server.RunTimeout, BaseException)
    assert not issubclass(server.RunTimeout, Exception)
    monkeypatch.setattr(server, "state", {**server.state, "killed": False, "user": False, "timed_out": True, "busy": False})
    with pytest.raises(server.RunTimeout):
        server._check()

    # 2. If _submit times out and even graceful unwind times out, returns clean text error (NEVER raw FutTimeout!)
    interrupted = []

    class StuckFut:
        def result(self, timeout=None):
            raise FutTimeout()

    monkeypatch.setattr(server, "state", {**server.state, "killed": False, "user": False, "timed_out": False, "busy": False})
    monkeypatch.setattr(server, "_interrupt", lambda exc: interrupted.append(exc))
    monkeypatch.setattr(server.EXEC, "submit", lambda fn: StuckFut())
    res = server._submit(lambda: "ok", timeout=2)
    assert interrupted == [server.RunTimeout]
    assert server.state["timed_out"] is True
    assert isinstance(res, list) and "timed out" in res[0].lower()

    # 3. If worker is already busy from an unwinding run, _submit fails fast cleanly without queueing a zombie!
    submitted = []
    server._busy_done.clear()
    monkeypatch.setattr(server, "state", {**server.state, "busy": True})
    monkeypatch.setattr(server.EXEC, "submit", lambda fn: submitted.append(1))
    res2 = server._submit(lambda: "ok", timeout=0.05)
    assert submitted == []
    assert isinstance(res2, list) and "still" in res2[0].lower()
    server._busy_done.set()


def test_submit_run_timeout_cleans_up_without_escaping_and_serializes_concurrent_callers(monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    # Isolated single-worker executor so we exercise the REAL _submit / _exec / _observe / _check path
    ex = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(server, "EXEC", ex)
    monkeypatch.setattr(server, "state", {
        **server.state, "busy": False, "acting": False, "killed": False, "timed_out": False,
        "job_token": 0, "user": False, "done": False, "task_active": False, "overlay": None,
    })
    server._busy_done.set()

    try:
        # 1A. Real _exec timing out via _check() -> clears timed_out, skips after_action(), unlocks, never raises RunTimeout
        after_calls, unlocked = [], []
        d = SimpleNamespace(
            detached={}, ghosts={}, _awake_bg=set(),
            mark=lambda: None,
            after_action=lambda: after_calls.append(1) or "after",
            unlock_windows=lambda clear_claims=False: unlocked.append(clear_claims),
            route_note=lambda t0: "input: bg",
            release_ghosts=lambda: None,
        )
        ns = {"spin": lambda: [server._check() or time.sleep(0.01) for _ in range(500)]}
        monkeypatch.setattr(server, "state", {**server.state, "desk": d, "cdp": None, "ns": ns})
        monkeypatch.setattr(server.FOCUS, "arm", lambda: None)
        monkeypatch.setattr(server.FOCUS, "disarm", lambda *a, **k: None)
        monkeypatch.setattr(server.HOOKS, "start", lambda **k: None)
        monkeypatch.setattr(server.HOOKS, "stop", lambda: None)
        monkeypatch.setattr(server.inputs, "release_all", lambda: None)

        res1 = server._submit(server._exec, "x = 1\nspin()", False, timeout=0.08)
        assert isinstance(res1, list) and "RunTimeout" in res1[0] and "(aborted)" in res1[0]
        assert "stopped at line 2: spin()" in res1[0]
        assert after_calls == []
        assert unlocked == [False]
        assert server.state["timed_out"] is False and server.state["busy"] is False

        # 1B. Real _observe timing out via _check() -> returns clean error list and next _submit succeeds
        def slow_obs(*a):
            for _ in range(500):
                server._check()
                time.sleep(0.01)
            return ["ok"]

        monkeypatch.setattr(server, "_observe_body", slow_obs)
        res2 = server._submit(server._observe, None, "auto", None, False, False, 1, 0.25, None, timeout=0.08)
        assert isinstance(res2, list) and "timed out" in res2[0].lower()
        assert server.state["timed_out"] is False and server.state["busy"] is False
        assert server._submit(lambda: ["recovered"], timeout=1.0) == ["recovered"]

        # 1C. Two concurrent _submit() callers cannot overlap execution
        started = threading.Event()
        release = threading.Event()
        ran = []

        def job1():
            ran.append("j1_start")
            started.set()
            release.wait(1.0)
            ran.append("j1_end")
            return ["j1"]

        out1, out2 = [], []
        t1 = threading.Thread(target=lambda: out1.append(server._submit(job1, timeout=1.0)))
        t1.start()
        assert started.wait(1.0)
        # While job1 is running, a concurrent caller with a short timeout gets clean busy error without overlapping
        out2.append(server._submit(lambda: ran.append("j2") or ["j2"], timeout=0.05))
        release.set()
        t1.join(2.0)
        assert out1 == [["j1"]]
        assert isinstance(out2[0], list) and "still" in out2[0][0].lower()
        assert ran == ["j1_start", "j1_end"]
    finally:
        ex.shutdown(wait=True)
        server._busy_done.set()


def test_a_run_stuck_past_its_timeout_says_at_which_line(monkeypatch):
    import threading
    from concurrent.futures import TimeoutError as FutTimeout
    from types import SimpleNamespace
    code = "a = 1\nready.set()\nstuck.wait(10)\nb = 2"
    ready, stuck = threading.Event(), threading.Event()
    worker = threading.Thread(target=lambda: exec(compile(code, "<run>", "exec"), {"ready": ready, "stuck": stuck}))
    worker.start()
    assert ready.wait(5)

    def never(timeout=None):
        raise FutTimeout()
    monkeypatch.setattr(server, "state", {**server.state, "busy": False, "tid": worker.ident, "code": code})
    monkeypatch.setattr(server, "_interrupt", lambda exc: None)
    monkeypatch.setattr(server.EXEC, "submit", lambda fn: SimpleNamespace(result=never))
    try:
        for _ in range(100):  # the thread may still be on its way from line 2 to line 3
            if "line 3" in server._stuck_at():
                break
            server.time.sleep(0.01)
        res = server._submit(server._exec, code, False, timeout=1)
        other = server._submit(lambda: "ok", timeout=1) if server.state.update(busy=False) is None else None
    finally:
        stuck.set()
        worker.join()
        server._busy_done.set()
    assert "retry in a moment" in res[0] and "stopped at line 3: stuck.wait(10)" in res[0]
    assert "stopped at" not in other[0]  # an observe() has no lines


def test_quiet_observe_and_its_return_value_are_never_cut():
    said = []

    class D:
        def observe(self, target=None, mode="tree"):
            return {"text": "cut", "full": "whole"}
    obs = server._echoing_observe(D(), said.append)
    assert obs(quiet=True) == "whole" and said == []
    assert obs() == "whole" and said == ["cut"]


def test_type_used_for_its_result_is_pythons_own():
    import ast
    typed = []
    ns = {"type": lambda t: typed.append(t), "__builtin_type__": type}
    code = "r=[type('a').__name__, type('a') is str, f'{type(1)}', str(type(2))]\ntype('hola')\n[type(c) for c in 'xy']"
    exec(compile(server._BuiltinType().visit(ast.parse(code)), "<t>", "exec"), ns)
    assert ns["r"] == ["str", True, "<class 'int'>", "<class 'int'>"]
    assert typed == ["hola", "x", "y"]                     # typing into the app is untouched


def test_no_separate_browser_unless_the_user_asked(monkeypatch):
    from types import SimpleNamespace
    import pytest
    from winhands.common import GuardBlocked
    made = []
    monkeypatch.setitem(server.state, "cdp", None)
    monkeypatch.setattr(server, "_get_cdp", lambda create=False: made.append(create) or SimpleNamespace(
        active=None, browser=lambda *a: "ok", new_tab=lambda *a: "ok", running=lambda: False))
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])

    class D:
        confirmed = False

        def __getattr__(self, name):
            return lambda *a, **k: None
    d = D()
    ns = server._namespace(d)
    for fn in ("browser", "new_tab"):
        with pytest.raises(GuardBlocked, match="own Brave/Chrome"):
            ns[fn]("https://x")
    assert made == []
    d.confirmed = True
    assert ns["browser"]("https://x") == "ok"


def test_kill_switch_leaves_altgr_q_to_the_keyboard_layout(monkeypatch):
    from types import SimpleNamespace

    def layout(char):
        def to_unicode(vk, sc, state, buf, n, flags, hkl):
            buf.value = char
            return len(char)
        return SimpleNamespace(GetKeyboardLayoutList=lambda n, p: 1, ToUnicodeEx=to_unicode)
    monkeypatch.setattr(server, "_u32", layout("@"))
    assert server._altgr_types_q() is True
    monkeypatch.setattr(server, "_u32", layout(""))
    assert server._altgr_types_q() is False


def test_kill_hook_stops_on_ctrl_left_alt_q_but_not_on_altgr_q(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    monkeypatch.setattr(server, "_u32", SimpleNamespace(CallNextHookEx=lambda *a: 0))
    monkeypatch.setattr(server, "_interrupt", lambda e: None)

    def press(*vks):
        monkeypatch.setattr(server, "state", {**server.state, "acting": True, "killed": False})
        server._mods.update(ctrl=False, alt=False)
        for vk in vks:
            k = server.KBD(vk=vk)
            server._kill_proc(0, 0x100, ctypes.addressof(k))
        server._mods.update(ctrl=False, alt=False)
        return server.state["killed"]
    assert press(0xA2, 0xA5, 0x51) is False                # AltGr+Q: Windows adds a left Ctrl of its own
    assert press(0xA2, 0xA4, 0x51) is True                 # Ctrl+LeftAlt+Q


def test_type_inside_isinstance_is_pythons_own():
    import ast
    typed = []
    ns = {"type": typed.append, "__builtin_type__": type}
    exec(compile(server._BuiltinType().visit(ast.parse('ok = isinstance("b", type("a"))')), "<t>", "exec"), ns)
    assert ns["ok"] is True and typed == []


def test_browser_opened_in_a_confirmed_run_is_confirmed_too(monkeypatch):
    from types import SimpleNamespace
    from winhands import cdp, server
    monkeypatch.setattr(server, "state", {"desk": SimpleNamespace(confirmed=True)})
    monkeypatch.setattr(server.atexit, "register", lambda f: None)
    monkeypatch.setattr(cdp, "CDPDesk", lambda *a, **kw: SimpleNamespace(confirmed=False, close=None))
    assert server._get_cdp(create=True).confirmed is True


def test_an_idle_browser_object_does_not_allow_starting_one_unasked(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import server, uia
    d = object.__new__(uia.Desk)
    d.confirmed = False
    c = SimpleNamespace(active=None, running=lambda: False, browser=lambda *a: "started", **dict.fromkeys(
        ("tabs", "tab", "new_tab", "close_tab", "navigate", "reload", "back", "forward", "js", "hover", "dialog")))
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    with pytest.raises(winhands.common.GuardBlocked):
        server._namespace(d, c)["browser"]("https://x")
    c.running = lambda: True
    assert server._namespace(d, c)["browser"]("https://x") == "started"


def test_new_tab_never_starts_a_browser_unasked_even_with_an_idle_browser_object(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import server, uia
    d = object.__new__(uia.Desk)
    d.confirmed = False
    c = SimpleNamespace(active=None, running=lambda: False, new_tab=lambda *a: "started")
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    ns = server._namespace(d, c)
    with pytest.raises(winhands.common.GuardBlocked):
        ns["new_tab"]("https://x")
    d.confirmed = True
    assert ns["new_tab"]("https://x") == "started"


def test_type_tells_in_the_output_of_run_when_enter_was_not_pressed(monkeypatch, capsys):
    from types import SimpleNamespace
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    said = []
    ns = server._namespace(SimpleNamespace(**{**dict.fromkeys(server.DESK_HELPERS),
                                           "type": lambda *a: "Enter was not pressed"}), c=None)
    ns["print"] = said.append                                            # what run() puts there: it is not sys.stdout
    ns["type"]("123456", id=1, enter=True)
    assert said == ["Enter was not pressed"] and capsys.readouterr().out == ""

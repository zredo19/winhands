import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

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
    assert ov.calls == [("hide", 1.0)]                         # done: the cursor fades out shortly after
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
    ov.pos, ov.cursor_only, ov.visible = (5, 5), True, True
    hidden, shown = [], []
    ov._hide, ov._show = lambda: hidden.append(1), lambda h: shown.append(h)
    ov.gate = lambda pos: False
    ov._moved()
    assert hidden and not shown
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
    monkeypatch.setattr(server, "FOCUS", SimpleNamespace(arm=lambda *a: None, disarm=lambda *a: None))
    monkeypatch.setattr(server, "HOOKS", SimpleNamespace(start=lambda: None, stop=lambda: None))
    monkeypatch.setattr(server, "_namespace", lambda desk, cdp=None: {"done": lambda: server.state.__setitem__("done", True)})

    server._observe(None, "windows", None, False, False, 4, 0.25, 1280)
    assert unlocks == [False]

    server._exec("x = 1", confirm=False)
    assert unlocks == [False, False]

    server._exec("done()", confirm=False)
    assert unlocks == [False, False, True]

    server._exec("raise RuntimeError('boom')", confirm=False)
    assert unlocks == [False, False, True, False]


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


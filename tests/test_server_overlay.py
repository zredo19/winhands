import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from types import SimpleNamespace

from winhands import background_mode, input_policy, overlay, server


class _FakeWindowOverlay:
    def __init__(self):
        self.calls = []
        self.windows = (999001,)

    def show_target(self, hwnd, provider=None, state="acting", text=None):
        self.calls.append(("show_target", hwnd, provider, state, text))

    def set_provider(self, client_name):
        self.calls.append(("set_provider", client_name))

    def set_state(self, state, text=None):
        self.calls.append(("set_state", state, text))

    def hide(self):
        self.calls.append(("hide",))


def _ctx(name):
    return SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(client_info=SimpleNamespace(name=name))))


def test_tint_tracks_provider_and_notifies_background_mode_if_available(monkeypatch):
    monkeypatch.setattr(server, "state", {**server.state, "overlay": None, "provider": None, "bg_overlay_active": False})
    monkeypatch.setattr(input_policy, "_mode", "normal")
    seen = []
    monkeypatch.setattr(background_mode, "set_provider", seen.append, raising=False)
    server._tint(_ctx("Antigravity"))
    assert server.state["provider"] == "antigravity"
    assert seen == ["antigravity"]

    monkeypatch.delattr(background_mode, "set_provider", raising=False)
    server._tint(_ctx("codex-mcp-client"))
    assert server.state["provider"] == "codex"


def test_background_mode_overlay_hooks_show_and_hide_target_overlay(monkeypatch):
    fake = _FakeWindowOverlay()
    desk = SimpleNamespace(hidden=set())
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    monkeypatch.setattr(server, "state", {**server.state, "overlay": None, "desk": desk, "provider": None,
                                          "bg_overlay_active": False, "acting": False})
    monkeypatch.setattr(input_policy, "_mode", "background")
    status = {"mode": "background", "target": "12345", "state": "ACTIVE"}
    monkeypatch.setattr(background_mode, "input_status", lambda: status)

    server._tint(_ctx("claude-code"))
    assert fake.calls[-1] == ("show_target", 12345, "claude", "thinking", "claude in background · Ctrl+P pauses")
    assert 999001 in desk.hidden

    server._overlay_on(desk)
    assert fake.calls[-1] == ("show_target", 12345, "claude", "acting", "claude in background · Ctrl+P pauses")

    server._overlay_end(None, stopped=False, done=False)
    assert fake.calls[-1] == ("show_target", 12345, "claude", "thinking", "claude in background · Ctrl+P pauses")

    # Paused / PAUSE_FAILED hides the target overlay
    status["state"] = "PAUSED"
    server._overlay_on(desk)
    assert fake.calls[-1] == ("set_state", "paused", None)

    status["state"] = "PAUSE_FAILED"
    server._overlay_end(None, stopped=False, done=False)
    assert fake.calls[-1] == ("set_state", "paused", None)

    # Disarmed / closed hides the target overlay
    status.update({"mode": "disarmed", "target": None, "state": None})
    server._overlay_end(None, stopped=False, done=False)
    assert fake.calls[-1] == ("hide",)

    # Switching back to normal mode hides any active background overlay cleanly
    status.update({"mode": "background", "target": "12345", "state": "ACTIVE"})
    server._overlay_on(desk)
    assert server.state["bg_overlay_active"] is True
    monkeypatch.setattr(input_policy, "_mode", "normal")
    server._overlay_end(None, stopped=False, done=False)
    assert fake.calls[-1] == ("hide",)
    assert server.state["bg_overlay_active"] is False


def test_overlay_end_done_in_background_exits_to_normal_and_hides_overlay(monkeypatch):
    fake = _FakeWindowOverlay()
    desk = SimpleNamespace(hidden=set())
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    monkeypatch.setattr(server, "state", {**server.state, "overlay": None, "desk": desk, "provider": "codex",
                                          "bg_overlay_active": True, "acting": False})
    monkeypatch.setattr(input_policy, "_mode", "background")
    calls = []

    def fake_input_mode(mode, targets=None):
        calls.append((mode, targets))
        if mode == "normal":
            input_policy._enter_normal()
        return {"mode": mode}

    monkeypatch.setattr(background_mode, "input_mode", fake_input_mode)

    # stopped=True keeps stopped state even if done=True
    server._overlay_end(None, stopped=True, done=True)
    assert calls == []
    assert fake.calls[-1] == ("set_state", "stopped", None)
    assert not input_policy.is_normal()

    # done=True without stop restores normal mode and hides the background overlay
    server.state["bg_overlay_active"] = True
    server._overlay_end(None, stopped=False, done=True)
    assert calls == [("normal", None)]
    assert fake.calls[-1] == ("hide",)
    assert server.state["bg_overlay_active"] is False
    assert input_policy.is_normal()

    # Best-effort: failing input_mode("normal") never raises and still hides overlay
    monkeypatch.setattr(input_policy, "_mode", "background")
    server.state["bg_overlay_active"] = True
    monkeypatch.setattr(background_mode, "input_mode", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("busy")))
    server._overlay_end(None, stopped=False, done=True)
    assert fake.calls[-1] == ("hide",)
    assert server.state["bg_overlay_active"] is False


def test_bg_overlay_sync_syncs_provider_when_mismatched_or_missing(monkeypatch):
    fake = _FakeWindowOverlay()
    desk = SimpleNamespace(hidden=set())
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    monkeypatch.setattr(server, "state", {**server.state, "overlay": None, "desk": desk, "provider": "codex",
                                          "bg_overlay_active": False, "acting": False})
    monkeypatch.setattr(input_policy, "_mode", "background")
    synced = []
    monkeypatch.setattr(background_mode, "set_provider", synced.append, raising=False)

    # Missing "provider" key in status -> syncs once without looping
    status = {"mode": "background", "target": "12345", "state": "ACTIVE"}
    monkeypatch.setattr(background_mode, "input_status", lambda: status)
    server._bg_overlay_sync("thinking")
    assert synced == ["codex"]
    assert fake.calls[-1] == ("show_target", 12345, "codex", "thinking", "codex in background · Ctrl+P pauses")

    # Matching provider -> does not call set_provider redundantly
    status["provider"] = "codex"
    server._bg_overlay_sync("acting")
    assert synced == ["codex"]
    assert fake.calls[-1] == ("show_target", 12345, "codex", "acting", "codex in background · Ctrl+P pauses")

    # Failing set_provider is best-effort and still renders target overlay
    status["provider"] = "claude"
    monkeypatch.setattr(background_mode, "set_provider", lambda p: (_ for _ in ()).throw(RuntimeError("boom")),
                        raising=False)
    server._bg_overlay_sync("thinking")
    assert fake.calls[-1] == ("show_target", 12345, "codex", "thinking", "codex in background · Ctrl+P pauses")


def test_background_observe_windows_ocr_and_non_canvas_auto(monkeypatch):
    from winhands import background_capture
    fake = _FakeWindowOverlay()
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    monkeypatch.setattr(input_policy, "_mode", "background")
    monkeypatch.setattr(background_mode, "_state", {
        **background_mode._state,
        "sessions": {"123": object()},
        "current": "123",
        "needs_observation": {"123"},
        "provider": "claude",
    })
    monkeypatch.setattr(background_mode, "input_status",
                        lambda: {"mode": "background", "target": "123", "state": "ACTIVE", "provider": "claude"})

    # 1. mode="windows" works even when disarmed / _bg_session() is None
    disarmed_desk = SimpleNamespace(
        hidden=set(),
        _bg_session=lambda: None,
        windows=lambda: 'hwnd=123 "Notepad" exe=notepad.exe [0,0,500,400] normal',
    )
    monkeypatch.setattr(server, "state", {**server.state, "desk": disarmed_desk, "overlay": None, "provider": "claude"})
    assert server._observe(None, "windows", None, False, False, 4, 0.25, 1280) == [
        'hwnd=123 "Notepad" exe=notepad.exe [0,0,500,400] normal'
    ]

    # 2. mode="ocr" clears needs_observation for the authorized target
    fake_vis = SimpleNamespace(ocr=lambda reg: [("Hello", (10, 20, 50, 40))])
    monkeypatch.setattr(server, "_vision", lambda: fake_vis)
    obs_calls = []
    desk = SimpleNamespace(
        hidden=set(),
        _bg_session=lambda: object(),
        windows=lambda: "w",
        observe=lambda t, m: obs_calls.append((t, m)) or {"text": "window tree", "canvas": False, "hwnd": 123},
        background=lambda *a, **k: "bg",
    )
    monkeypatch.setattr(server, "state", {**server.state, "desk": desk, "overlay": None, "provider": "claude"})
    ocr_res = server._observe(None, "ocr", None, False, False, 4, 0.25, 1280)
    assert '"Hello" @10,20 40x20' in ocr_res[0]
    assert "123" not in background_mode._state["needs_observation"]

    # 3. mode="auto" on non-canvas UIA window returns tree only without WGC capture
    background_mode._state["needs_observation"].add("123")
    monkeypatch.setattr(background_capture, "shot", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no WGC")))
    auto_res = server._observe(None, "auto", None, False, False, 4, 0.25, 1280)
    assert auto_res == ["window tree"]
    assert obs_calls == [(None, "tree")]
    assert "123" not in background_mode._state["needs_observation"]

    # 4. mode="auto" on canvas window DOES attach a pinned shot
    published = []
    desk.observe = lambda t, m: {"text": "canvas tree", "canvas": True, "hwnd": 123}
    fake_shot = SimpleNamespace(id=5, size=(100, 80), box=(0, 0, 100, 80), background="bg-snap")
    monkeypatch.setattr(background_capture, "shot", lambda *a, **k: (fake_shot, b"jpegbytes"))
    monkeypatch.setattr(background_capture, "publish", published.append)
    canvas_res = server._observe(None, "auto", None, False, False, 4, 0.25, 1280)
    assert len(canvas_res) == 2 and isinstance(canvas_res[1], server.Image)
    assert "canvas tree" in canvas_res[0] and published == [["bg-snap"]]

    # 5. _namespace exposes background when Desk provides it and skips cleanly on minimal stubs
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    assert "background" in server._namespace(desk)
    minimal = SimpleNamespace(**{f: (lambda *a, **k: None) for f in server.DESK_HELPERS if f != "background"})
    assert "background" not in server._namespace(minimal)


def test_configure_background_only_and_done_keeps_background_isolation(monkeypatch):
    import os
    fake = _FakeWindowOverlay()
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    monkeypatch.setattr(overlay, "Overlay", lambda: (_ for _ in ()).throw(AssertionError("no normal Overlay")),
                        raising=False)
    monkeypatch.setattr(server.EXEC, "submit", lambda fn: None)
    monkeypatch.setattr(server.mcp, "run", lambda: None)
    low = getattr(server.mcp, "_lowlevel_server", None)
    if low is not None:
        monkeypatch.setattr(low, "name", low.name)
    monkeypatch.setattr(input_policy, "_background_only", False, raising=False)
    monkeypatch.setattr(input_policy, "_mode", "normal")
    monkeypatch.setattr(server, "state", {**server.state, "overlay": None, "bg_overlay_active": True})

    prev_bg = os.environ.pop("WINHANDS_BACKGROUND", None)
    try:
        server.main(background_only=True)
        assert os.environ.get("WINHANDS_BACKGROUND") == "1"
        assert input_policy.is_background_only() is True
        assert server.mcp.name == "winhands"
        assert not input_policy.is_normal()

        # In background_only, done() invokes input_mode("normal") which keeps background-idle (never physical normal)
        calls = []

        def bg_only_input_mode(mode, targets=None):
            calls.append(mode)
            input_policy._enter_normal()
            return {"mode": "background-idle"}

        monkeypatch.setattr(background_mode, "input_mode", bg_only_input_mode)
        server._overlay_end(None, stopped=False, done=True)
        assert calls == ["normal"]
        assert fake.calls[-1] == ("hide",)
        assert server.state["bg_overlay_active"] is False
        assert not input_policy.is_normal()
    finally:
        if prev_bg is None:
            os.environ.pop("WINHANDS_BACKGROUND", None)
        else:
            os.environ["WINHANDS_BACKGROUND"] = prev_bg


def test_observe_auto_attaches_in_background_only_and_prompts_when_no_target(monkeypatch):
    import pytest

    fake = _FakeWindowOverlay()
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    monkeypatch.setattr(input_policy, "_mode", "background")
    monkeypatch.setattr(input_policy, "is_background_only", lambda: True, raising=False)
    monkeypatch.setattr(background_mode, "_state", {
        **background_mode._state,
        "sessions": {},
        "current": None,
        "needs_observation": set(),
        "provider": "claude",
    })
    monkeypatch.setattr(background_mode, "input_status",
                        lambda: {"mode": "background-idle", "target": None, "state": None, "provider": "claude"})

    attached = []
    session = object()

    def fake_bg(target):
        attached.append(target)
        background_mode._state["sessions"]["777"] = session
        background_mode._state["current"] = "777"
        return "Notepad"

    desk = SimpleNamespace(
        hidden=set(),
        _bg_session=lambda: background_mode._state["sessions"].get(background_mode._state["current"]),
        windows=lambda: 'hwnd=777 "Notepad" exe=notepad.exe [0,0,500,400] normal',
        background=fake_bg,
        observe=lambda t, m: {"text": f"tree({t},{m})", "canvas": False, "hwnd": 777},
    )
    monkeypatch.setattr(server, "state", {**server.state, "desk": desk, "overlay": None, "provider": "claude"})

    # 1. No active target + mode="auto" returns window list + friendly hint
    idle_res = server._observe(None, "auto", None, False, False, 4, 0.25, 1280)
    assert 'hwnd=777 "Notepad"' in idle_res[0]
    assert "no active background window yet" in idle_res[0]
    assert attached == []

    # 2. Explicit target in background_only auto-attaches via d.background(target) and returns UIA tree
    res = server._observe("Notepad", "auto", None, False, False, 4, 0.25, 1280)
    assert attached == ["Notepad"]
    assert res == ["tree(Notepad,tree)"]

    # 3. Disarmed stays blocked even when is_background_only() is True
    background_mode._state["sessions"].clear()
    background_mode._state["current"] = None
    monkeypatch.setattr(input_policy, "_mode", "disarmed")
    with pytest.raises(input_policy.BackgroundBlockedError):
        server._observe(None, "windows", None, False, False, 4, 0.25, 1280)
    with pytest.raises(input_policy.BackgroundBlockedError):
        server._observe("Notepad", "auto", None, False, False, 4, 0.25, 1280)


def test_bg_overlay_sync_pushes_target_behind_on_switch_and_shot_clears_needs_observation(monkeypatch):
    from PIL import Image as PILImage
    from winhands import background_capture, uia, vision

    fake = _FakeWindowOverlay()
    monkeypatch.setattr(overlay, "window_overlay", lambda: fake)
    kept_behind = []
    monkeypatch.setattr(uia, "_keep_behind_foreground", lambda h: kept_behind.append(h) or True)

    status = {"mode": "background", "target": "123", "state": "ACTIVE", "provider": "claude"}
    session = SimpleNamespace(identity=SimpleNamespace(target_hwnd="123", target_pid=1, start_ticks="1", session="s" * 32),
                            state="ACTIVE", _epoch=1)
    monkeypatch.setattr(input_policy, "_mode", "background")
    monkeypatch.setattr(background_mode, "input_status", lambda: status)
    monkeypatch.setattr(background_mode, "_state", {
        **background_mode._state,
        "sessions": {"123": session},
        "current": "123",
        "needs_observation": {"123"},
        "provider": "claude",
    })

    desk = SimpleNamespace(hidden=set(), _bg_session=lambda: session, confirmed=False)
    monkeypatch.setattr(server, "state", {**server.state, "desk": desk, "overlay": None, "provider": "claude",
                                          "ns": None, "skills_loaded": [], "acting": False})
    monkeypatch.setattr(server.HOOKS, "start", lambda: None)
    monkeypatch.setattr(server.HOOKS, "stop", lambda: None)
    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    monkeypatch.setattr(vision, "pending", [])
    monkeypatch.setattr(vision, "SHOTS", {})

    # _tint and _overlay_on push target behind user's windows (including after switching target)
    server._tint(_ctx("claude-code"))
    status["target"] = "456"
    server._overlay_on(desk)
    server._overlay_end(None, stopped=False, done=False)
    assert kept_behind == [123, 456, 456]

    # observe(mode="shot") and observe(mode="both") and show() clear needs_observation on publish
    status["target"] = "123"
    fake_shot = SimpleNamespace(id=1, size=(20, 20), box=(0, 0, 20, 20), background="snap")
    monkeypatch.setattr(background_capture, "shot", lambda *a, **k: (fake_shot, b"jpg"))
    published = []
    monkeypatch.setattr(background_capture, "publish",
                        lambda snaps: (published.append(snaps), background_mode._state["needs_observation"].discard("123")))

    server._observe(None, "shot", None, False, False, 4, 0.25, 1280)
    assert "123" not in background_mode._state["needs_observation"]

    background_mode._state["needs_observation"].add("123")
    desk.observe = lambda t, m: {"text": "tree", "canvas": False, "hwnd": 123}
    server._observe(None, "both", None, False, False, 4, 0.25, 1280)
    assert "123" not in background_mode._state["needs_observation"]

    background_mode._state["needs_observation"].add("123")
    res = server._exec("show()", False)
    assert "ERROR:" not in res[0]
    assert "123" not in background_mode._state["needs_observation"]
    assert len(published) == 3


def test_background_border_hides_after_a_run_without_done(monkeypatch):
    import time as _t
    from winhands import input_policy
    hides, syncs = [], []
    monkeypatch.setattr(input_policy, "is_normal", lambda: False)
    monkeypatch.setattr(server, "_bg_overlay_sync", lambda s="thinking": syncs.append(s))
    monkeypatch.setattr(server, "_hide_bg_overlay", lambda: hides.append(1))
    monkeypatch.setattr(server, "BG_LINGER", 0.05)
    monkeypatch.setattr(server, "state", {**server.state, "acting": False})

    server._overlay_end(None, False, False)          # run ended without done(): thinking, then hidden
    assert syncs == ["thinking"] and hides == []
    _t.sleep(0.25)
    assert hides == [1]

    server._overlay_end(None, False, False)          # a new run/observe starting cancels the pending hide
    server._bg_linger_cancel()
    _t.sleep(0.25)
    assert hides == [1]

    server._overlay_end(None, True, False)           # stopped: shows "stopped", then hides too
    _t.sleep(0.25)
    assert syncs[-1] == "stopped" and hides == [1, 1]

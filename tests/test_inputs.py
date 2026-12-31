import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
from winhands import inputs
from winhands.inputs import _norm, interpolate, scan_of, combo


def test_norm_hits_every_pixel():
    # Windows maps normalized n -> pixel floor(n*w/65536); aiming at pixel centres hits all
    for w in (768, 1080, 1920, 3840):
        assert all(_norm(p, w) * w >> 16 == p for p in range(w))


def test_interpolate_limits_step_and_keeps_endpoints():
    pts = interpolate([(0, 0), (100, 0), (100, 30)], max_step=10)
    assert pts[0] == (0, 0) and pts[-1] == (100, 30)
    assert (100, 0) in pts
    assert all(abs(x1 - x0) <= 10 and abs(y1 - y0) <= 10 for (x0, y0), (x1, y1) in zip(pts, pts[1:]))


def test_interpolate_single_point():
    assert interpolate([(5, 5)]) == [(5, 5)]


def test_scan_codes_named_and_extended():
    assert scan_of("w") == 0x11 and scan_of("W") == 0x11
    assert scan_of("space") == 0x39 and scan_of("shift") == 0x2A
    assert scan_of("up") == 0xE048 and scan_of("delete") == 0xE053  # E0-prefixed
    assert scan_of(0x1C) == 0x1C  # raw scan code passes through


def test_combo_parses_modifiers_in_order():
    assert combo("ctrl+shift+s") == [0x1D, 0x2A, 0x1F]
    assert combo("alt+f4") == [0x38, 0x3E]


def test_extended_flag_only_for_e0_codes():
    assert inputs.key_input(0xE048).u.ki.dwFlags & 0x1          # EXTENDEDKEY
    assert not inputs.key_input(0x38).u.ki.dwFlags & 0x1        # left Alt is NOT extended
    assert inputs.key_input(0x38, up=True).u.ki.dwFlags & 0x2   # KEYUP


def test_busy_only_while_injecting_or_holding(monkeypatch):
    monkeypatch.setattr(inputs, "held", set())
    inputs.last[0] = 0.0
    assert not inputs.busy()
    inputs.last[0] = inputs.time.monotonic()
    assert inputs.busy()
    inputs.last[0] = 0.0
    inputs.held.add(("key", 0x11))
    assert inputs.busy()


def test_touch_asks_guard_before_marking(monkeypatch):
    def refuse():
        raise RuntimeError("user is busy")
    monkeypatch.setattr(inputs, "guard", refuse)
    inputs.last[0] = 0.0
    try:
        inputs.touch()
    except RuntimeError:
        pass
    assert inputs.last[0] == 0.0


def test_mouse_down_reports_the_click_to_the_overlay(monkeypatch):
    sent, clicks = [], []
    monkeypatch.setattr(inputs, "send", lambda *a: sent.append(a))
    monkeypatch.setattr(inputs, "on_click", clicks.append, raising=False)
    monkeypatch.setattr(inputs, "held", set())
    inputs.mouse_down("right")
    assert clicks == ["right"] and len(sent) == 1
    inputs.mouse_up("right")
    assert clicks == ["right"]                                  # a release is not a click


def test_send_remembers_where_the_last_real_input_landed(monkeypatch):
    monkeypatch.setattr(inputs, "_raw", lambda *a: None)
    monkeypatch.setattr(inputs, "guard", None)
    monkeypatch.setattr(inputs, "_cursor", lambda: (-1500, 300))
    inputs.send(inputs.key_input(inputs.scan_of("a")))
    assert inputs.last_at[0] is None                                   # keys land in the foreground window
    inputs.send(inputs.INPUT(type=0))                                  # a mouse event
    assert inputs.last_at[0] == (-1500, 300)


def test_where_follows_the_latest_real_input_then_the_target(monkeypatch):
    monkeypatch.setattr(inputs, "_foreground", lambda: 77)
    monkeypatch.setattr(inputs, "last_v", [0.0])
    inputs.last[0], inputs.last_at[0] = 100.0, (-1500, 300)
    assert inputs.where(target=5, since=90.0) == (-1500, 300)          # clicked on the left monitor during this run
    inputs.last_at[0] = None
    assert inputs.where(target=5, since=90.0) == 77                    # typed: the foreground window, even long after
    assert inputs.where(target=5, since=120.0) == 5                    # no input yet in this run: the target window
    assert inputs.where(target=None, since=120.0) == 77


def _dialog_fakes(monkeypatch, defid):
    """vkey on a Win32 dialog (#32770) with a fake user32: DM_GETDEFID answers `defid` (None = no default)."""
    from types import SimpleNamespace
    posted = []

    def send_timeout(h, msg, wp, lp, flags, ms, res):
        assert msg == 0x0400  # DM_GETDEFID
        if defid is None:
            return 1
        res._obj.value = (0x534B << 16) | defid  # DC_HASDEFID
        return 1
    fake = SimpleNamespace(SendMessageTimeoutW=send_timeout, GetDlgItem=lambda h, i: 900 + i,
                           PostMessageW=lambda h, m, wp, lp: posted.append((h, m, wp, lp)) or 1)
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 42)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "#32770")
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)
    return posted


def test_enter_in_a_dialog_presses_its_default_button(monkeypatch):
    posted = _dialog_fakes(monkeypatch, defid=6)  # IDYES of a Yes/No box
    inputs.vkey("enter", hwnd=42)
    assert posted == [(42, 0x0111, 6, 906)]       # WM_COMMAND(IDYES) from the Yes button


def test_enter_in_a_dialog_without_default_sends_idok(monkeypatch):
    posted = _dialog_fakes(monkeypatch, defid=None)
    inputs.vkey("Enter", times=2, hwnd=42)
    assert posted == [(42, 0x0111, 1, 901)] * 2



def _fg_fakes(monkeypatch, fg, target=42, consent=False):
    """Foreground `fg`, winhands' target `target`; GA_ROOTOWNER of 43 is 42 (a dialog of the target)."""
    from types import SimpleNamespace
    sent, posted = [], []
    fake = SimpleNamespace(GetForegroundWindow=lambda: fg, GetAncestor=lambda h, f: 42 if h == 43 else h,
                           GetWindowTextW=lambda h, buf, n: setattr(buf, "value", "Juego") or 5)
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_foreground", lambda: fg)
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "consent", consent)
    monkeypatch.setattr(inputs, "target_hwnd", (lambda: target) if target else None)
    monkeypatch.setattr(inputs, "_raw", lambda *a: sent.append(a))
    monkeypatch.setattr(inputs, "guard", None)
    monkeypatch.setattr(inputs, "on_action", None)
    monkeypatch.setattr(inputs, "_cursor", lambda: (0, 0))
    monkeypatch.setattr(inputs, "vkey", lambda spec, times=1, hwnd=None: posted.append(("key", spec, times, hwnd)))
    monkeypatch.setattr(inputs, "vtext", lambda s, hwnd=None: posted.append(("text", s, hwnd)))
    return sent, posted


def test_real_input_never_lands_in_the_users_window(monkeypatch):
    import pytest
    sent, posted = _fg_fakes(monkeypatch, fg=99)              # the user's game is in front
    assert "Juego" in inputs.real_input_block()
    inputs.press("ctrl+s")                                    # goes to the target in the background instead
    inputs.text("hola")
    inputs.type_keys("w")
    assert posted == [("key", "ctrl+s", 1, 42), ("text", "hola", 42), ("text", "w", 42)] and sent == []
    with pytest.raises(inputs.ForegroundBlocked):            # no background twin: refused, nothing sent
        inputs.key_down("w")
    with pytest.raises(inputs.ForegroundBlocked):
        inputs.move_rel(30, 0)
    assert sent == []


def test_real_input_goes_ahead_into_winhands_own_window_or_with_consent(monkeypatch):
    sent, posted = _fg_fakes(monkeypatch, fg=42)              # a game winhands plays, in front
    assert inputs.real_input_block() is None and inputs.real_input_block(steal=True)
    inputs.press("w")
    assert sent and posted == []
    sent, posted = _fg_fakes(monkeypatch, fg=43)              # its own dialog in front
    assert inputs.real_input_block() is None
    sent, posted = _fg_fakes(monkeypatch, fg=99, consent=True)  # the user said yes for this run
    assert inputs.real_input_block() is None and inputs.real_input_block(steal=True) is None


def test_no_target_and_the_user_in_front_refuses(monkeypatch):
    import pytest
    sent, posted = _fg_fakes(monkeypatch, fg=99, target=None)
    with pytest.raises(inputs.ForegroundBlocked):
        inputs.text("hola")
    assert sent == [] and posted == []


def test_user_idle_does_not_count_our_own_input(monkeypatch):
    from types import SimpleNamespace

    def li(when):
        def get(p):
            p._obj.dwTime = when
            return 1
        return get
    monkeypatch.setattr(inputs, "_k32", SimpleNamespace(GetTickCount=lambda: 10_000))
    monkeypatch.setattr(inputs, "last_tick", [9_950])
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(GetLastInputInfo=li(9_960)))
    assert inputs.user_idle() == float("inf")                 # that input was our own SendInput
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(GetLastInputInfo=li(9_700)))
    assert abs(inputs.user_idle() - 0.3) < 1e-9               # the user, 0.3 s ago


def test_keys_without_a_click_point_go_where_the_keyboard_would(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    classes = {1: "Notepad", 2: "Edit", 3: "msctls_statusbar32", 4: "Edit"}
    kids = [2, 3]
    focus = [0]

    def gti(tid, p):
        ctypes.cast(p, ctypes.POINTER(inputs.GUITHREADINFO))[0].hwndFocus = focus[0]
        return 1

    def enum(h, cb, lp):
        for k in kids:
            cb(k, 0)
    monkeypatch.setattr(inputs, "_class_name", lambda h: classes[h])
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        GetGUIThreadInfo=gti, GetWindowThreadProcessId=lambda h, p: 7, IsChild=lambda a, b: b in kids,
        EnumChildWindows=enum, IsWindowVisible=lambda h: 1))
    assert inputs._keyboard_child(1) == 2        # never activated: the only text box
    focus[0] = 3
    assert inputs._keyboard_child(1) == 3        # the control that has the focus
    focus[0], kids[:] = 0, [2, 4]
    assert inputs._keyboard_child(1) == 1        # two text boxes: no guessing


def test_a_background_chromium_window_hears_it_is_active_before_input(monkeypatch):
    from types import SimpleNamespace
    sent, posted = [], []
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, GetForegroundWindow=lambda: 77, IsWindow=lambda h: 1,
        SendMessageTimeoutW=lambda h, m, w, l, f, t, r: sent.append((h, m, w)),
        PostMessageW=lambda h, m, w, l: posted.append((h, m, w))))
    monkeypatch.setattr(inputs, "_class_name", lambda h: {5: "Chrome_WidgetWin_1", 6: "Notepad"}.get(h, ""))
    monkeypatch.setattr(inputs, "fake_active", set())
    inputs._page_focus(5)                                  # parked Brave: WM_ACTIVATE(WA_ACTIVE) to it only
    inputs._page_focus(6)                                  # not Chromium: nothing
    inputs._page_focus(77)                                 # (never the user's window in front)
    assert sent == [(5, 0x0006, 1)]
    inputs.release_page_focus()                            # task over: it hears it is inactive again
    assert posted == [(5, 0x0006, 0)] and inputs.fake_active == set()


def test_vkey_modifier_chord_sends_synchronously_while_modifiers_are_set(monkeypatch):
    from types import SimpleNamespace
    events, ctrl_held = [], [False]
    fake = SimpleNamespace(
        GetWindowThreadProcessId=lambda h, p: 2,
        AttachThreadInput=lambda a, b, on: events.append(("attach", on)) or 1,
        GetKeyboardState=lambda buf: 1,
        SetKeyboardState=lambda buf: ctrl_held.__setitem__(0, bool(buf[0x11] & 0x80)) or 1,
        SendMessageTimeoutW=lambda h, m, wp, lp, fl, ms, r: events.append(("send", m, wp, ctrl_held[0])) or 1,
        PostMessageW=lambda h, m, wp, lp: events.append(("post", m, wp)) or 1,
    )
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_k32", SimpleNamespace(GetCurrentThreadId=lambda: 1))
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 42)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_vk_of", lambda k: (ord("A"), 0x1E))
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)
    inputs.vkey("ctrl+a", hwnd=42)
    assert ("send", 0x0100, ord("A"), True) in events
    assert ("send", 0x0101, ord("A"), True) in events
    assert not any(e[0] == "post" for e in events)
    assert ctrl_held[0] is False                           # modifier state restored afterwards


def test_vwheel_on_covered_chromium_uses_page_keys(monkeypatch):
    from types import SimpleNamespace
    keys = []
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77))
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 9)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "notify_move", lambda x, y: None)
    monkeypatch.setattr(inputs, "vkey", lambda spec, times=1, hwnd=None: keys.append((spec, times, hwnd)))
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)
    inputs.vwheel(-6, 500, 400, hwnd=9)
    inputs.vwheel(3, 500, 400, hwnd=9)
    assert keys == [("pgdn", 2, 9), ("pgup", 1, 9)]


def test_release_page_focus_sync_and_skip_peer_windows(monkeypatch):
    from types import SimpleNamespace
    sent, posted = [], []
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 77, IsWindow=lambda h: 1,
        SendMessageTimeoutW=lambda h, m, w, l, f, t, r: sent.append((h, m, w)),
        PostMessageW=lambda h, m, w, l: posted.append((h, m, w)),
    ))
    monkeypatch.setattr(inputs, "fake_active", {5, 6})
    # hwnd 6 is claimed by another live winhands peer -> skip it; hwnd 5 gets sync WA_INACTIVE before unlock
    inputs.release_page_focus(skip={6}, sync=True)
    assert sent == [(5, 0x0006, 0)] and posted == [] and inputs.fake_active == set()


def test_vkey_restore_preserves_async_modifier_changes_and_waits_for_same_thread_typing(monkeypatch):
    from types import SimpleNamespace
    restored = []
    async_state = {0x11: 0x8000, 0xA2: 0x8000, 0x10: 0}  # Ctrl initially held by user, Shift up
    idle_vals = iter([0.05, 0.10, 0.30])
    waited = []

    def get_kb(buf):
        buf[0x11] = 0x80
        buf[0xA2] = 0x80
        buf[0x10] = 0x00
        return 1

    def set_kb(buf):
        restored.append({vk: buf[vk] for vk in (0x10, 0x11, 0xA2)})
        return 1

    def send_timeout(h, m, wp, lp, fl, ms, r):
        # Mid-send: user physically releases Ctrl and presses Shift!
        async_state[0x11] = 0
        async_state[0xA2] = 0
        async_state[0x10] = 0x8000
        return 1

    fake = SimpleNamespace(
        GetForegroundWindow=lambda: 99,  # another Brave window on the SAME UI thread (tid=2)
        GetAncestor=lambda h, f: h,
        GetWindowThreadProcessId=lambda h, p: 2,
        AttachThreadInput=lambda a, b, on: 1,
        GetKeyboardState=get_kb,
        SetKeyboardState=set_kb,
        GetAsyncKeyState=lambda vk: async_state.get(vk, 0),
        SendMessageTimeoutW=send_timeout,
    )
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_k32", SimpleNamespace(GetCurrentThreadId=lambda: 1))
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 42)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_vk_of", lambda k: (ord("A"), 0x1E))
    monkeypatch.setattr(inputs, "user_idle", lambda: next(idle_vals, 0.5))
    monkeypatch.setattr(inputs.time, "sleep", lambda s: waited.append(s))
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)

    inputs.vkey("ctrl+a", hwnd=42)
    assert len(waited) == 2                                         # waited while user actively typed on same thread
    assert restored[0][0x11] == 0x80                                # Ctrl forced down for chord
    assert restored[-1] == {0x10: 0x80, 0x11: 0x00, 0xA2: 0x00}     # Ctrl NOT stuck; user's Shift preserved!


def test_virtual_pointer_actions_update_last_v_hwnd_before_on_move(monkeypatch):
    from types import SimpleNamespace
    seen = []
    fake = SimpleNamespace(
        PostMessageW=lambda *a: 1, ScreenToClient=lambda h, p: 1,
        GetForegroundWindow=lambda: 99, GetWindowRect=lambda h, r: 1,
    )
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda x=None, y=None, hwnd=None: hwnd or 55)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_page_focus", lambda h, **k: None)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Notepad")
    monkeypatch.setattr(inputs, "on_move", lambda x, y: seen.append((x, y, inputs.last_v_hwnd[0])))
    monkeypatch.setattr(inputs, "on_click", None)
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)
    monkeypatch.setattr(inputs, "sleep", lambda s: None)

    inputs.vmove(10, 20, hwnd=101)
    inputs.vclick_at(30, 40, hwnd=102, hold=0)
    inputs.vwheel(-3, 50, 60, hwnd=103)
    inputs.vdrag([(1, 1), (5, 5)], duration=0, hwnd=104)
    assert (10, 20, 101) in seen
    assert (30, 40, 102) in seen
    assert (50, 60, 103) in seen
    assert (5, 5, 104) in seen
    assert inputs.last_v_hwnd[0] == 104


def test_vkey_clears_unrequested_modifiers_on_chords_and_plain_keys(monkeypatch):
    from types import SimpleNamespace

    kb_sets, sent, posted = [], [], []
    async_state = {0x10: 0x8000, 0xA0: 0x8000}  # user is holding Shift in Velox!

    def get_kb(buf):
        buf[0x10] = 0x80
        buf[0xA0] = 0x80
        return 1

    def set_kb(buf):
        kb_sets.append({vk: buf[vk] for vk in (0x10, 0xA0, 0x11, 0xA2, 0x12, 0xA4)})
        return 1

    fake = SimpleNamespace(
        GetForegroundWindow=lambda: 77,
        GetAncestor=lambda h, f: h,
        GetWindowThreadProcessId=lambda h, p: 2 if h == 42 else 3,
        AttachThreadInput=lambda a, b, on: 1,
        GetKeyboardState=get_kb,
        SetKeyboardState=set_kb,
        GetAsyncKeyState=lambda vk: async_state.get(vk, 0),
        MapVirtualKeyW=lambda vk, t: 0x1E,
        SendMessageTimeoutW=lambda h, m, wp, lp, fl, ms, r: sent.append((m, wp)) or 1,
        PostMessageW=lambda h, m, wp, lp: posted.append((m, wp)) or 1,
    )
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_k32", SimpleNamespace(GetCurrentThreadId=lambda: 1))
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 42)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)

    # 1. Chord ctrl+a while user holds Shift: Shift MUST be cleared so Chrome never sees Ctrl+Shift+A!
    inputs.vkey("ctrl+a", hwnd=42)
    assert kb_sets[0][0x11] == 0x80 and kb_sets[0][0xA2] == 0x80
    assert kb_sets[0][0x10] == 0x00 and kb_sets[0][0xA0] == 0x00
    assert kb_sets[-1][0x10] == 0x80  # user's Shift restored

    # 2. Plain enter while user holds Shift: Shift MUST be cleared so Omnibox never sees Shift+Enter (new window)!
    kb_sets.clear()
    sent.clear()
    posted.clear()
    inputs.vkey("enter", hwnd=42)
    assert kb_sets and kb_sets[0][0x10] == 0x00 and kb_sets[0][0xA0] == 0x00
    assert (0x0100, 0x0D) in sent and (0x0102, 0x0D) in sent and (0x0101, 0x0D) in sent
    assert posted == []
    assert kb_sets[-1][0x10] == 0x80  # user's Shift restored


def test_page_focus_rearms_when_same_thread_fg_or_user_input_and_vtext_sync_on_chromium(monkeypatch):
    from types import SimpleNamespace

    sent, posted = [], []
    tick = [100]
    fg = [16975934]  # user's foreground Chrome sharing UI thread tid=2 with background Chrome 395132!

    def fake_last_input(ptr):
        ptr._obj.dwTime = tick[0]
        return 1

    fake = SimpleNamespace(
        GetAncestor=lambda h, f: h,
        GetForegroundWindow=lambda: fg[0],
        GetWindowThreadProcessId=lambda h, p: 2 if h in (395132, 16975934) else 3,
        GetLastInputInfo=fake_last_input,
        SendMessageTimeoutW=lambda h, m, wp, lp, fl, ms, r: sent.append((h, m, wp)) or 1,
        PostMessageW=lambda h, m, wp, lp: posted.append((h, m, wp)) or 1,
    )
    monkeypatch.setattr(inputs, "_u32", fake)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 395132)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "on_action", None)
    inputs.fake_active.clear()

    # 1. Foreground Chrome 16975934 shares tid=2 with 395132 -> _page_focus MUST re-send WA_ACTIVE each call!
    inputs._page_focus(395132)
    inputs._page_focus(395132)
    assert sent.count((395132, 0x0006, 1)) == 2

    # 2. Different-thread foreground (tid=3): cached until user input advances dwTime, then re-arms WA_ACTIVE!
    sent.clear()
    fg[0] = 77  # Velox (tid=3)
    inputs.fake_active.clear()
    inputs._page_focus(395132)
    inputs._page_focus(395132)
    assert sent.count((395132, 0x0006, 1)) == 1
    tick[0] = 250  # user clicked/typed in Velox!
    inputs._page_focus(395132)
    assert sent.count((395132, 0x0006, 1)) == 2

    # 3. vtext() on Chromium sends WM_CHAR synchronously via SendMessageTimeoutW (no fire-and-forget drops!)
    sent.clear()
    posted.clear()
    inputs.vtext("abc", hwnd=395132)
    chars = [wp for h, m, wp in sent if m == 0x0102]
    assert chars == [ord("a"), ord("b"), ord("c")] and posted == []

    # 4. Embedded Chrome_WidgetWin_1 / WebView2 child inside non-Chrome top-level host also uses SendMessageTimeoutW
    sent.clear()
    posted.clear()
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1" if h == 9999 else "ApplicationFrameWindow")
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: 9999)
    inputs.vtext("xy", hwnd=8888)
    assert [wp for h, m, wp in sent if h == 9999 and m == 0x0102] == [ord("x"), ord("y")] and posted == []


def _fake_keys(monkeypatch, cls, answer=1):
    from types import SimpleNamespace
    log = []
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, GetWindowThreadProcessId=lambda h, p: 1, GetKeyboardState=lambda b: 1,
        SetKeyboardState=lambda b: 1,
        SendMessageTimeoutW=lambda h, m, w, l, f, t, r: (log.append(("sent", m, w)), answer)[1],
        PostMessageW=lambda h, m, w, l: log.append(("posted", m, w)) or 1))
    monkeypatch.setattr(inputs, "_k32", SimpleNamespace(GetCurrentThreadId=lambda: 1))
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a, **k: 42)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "_class_name", lambda h: cls)
    vks = {"enter": 0x0D, "tab": 9, "space": 0x20, "backspace": 8}
    monkeypatch.setattr(inputs, "_vk_of", lambda k: (vks.get(k, ord(k[0].upper())), 1))
    monkeypatch.setattr(inputs, "check", None)
    return log


def test_enter_tab_space_backspace_reach_the_app_once(monkeypatch):
    # The app's message loop makes the WM_CHAR of a posted key: posting another one typed it twice
    log = _fake_keys(monkeypatch, "RICHEDIT50W")
    for k, vk in (("enter", 0x0D), ("tab", 9), ("space", 0x20), ("backspace", 8)):
        log.clear()
        inputs.vkey(k, hwnd=42)
        assert log == [("posted", 0x100, vk), ("posted", 0x101, vk)]
    # Chromium gets them in order with typed text: sent, with the WM_CHAR nobody else makes
    log = _fake_keys(monkeypatch, "Chrome_WidgetWin_1")
    inputs.vkey("tab", hwnd=42)
    assert log == [("sent", 0x100, 9), ("sent", 0x102, 9), ("sent", 0x101, 9)]


def test_vtext_keeps_line_breaks_in_order(monkeypatch):
    log = _fake_keys(monkeypatch, "Edit")
    inputs.vtext("1\n2", hwnd=42)
    assert log == [("posted", 0x102, ord("1")), ("posted", 0x102, 0x0D), ("posted", 0x102, ord("2"))]


def test_a_busy_chromium_window_raises_instead_of_losing_ctrl(monkeypatch):
    import pytest
    log = _fake_keys(monkeypatch, "Chrome_WidgetWin_1", answer=0)
    with pytest.raises(inputs.InputNotDelivered):
        inputs.vkey("ctrl+a", hwnd=42)
    assert len(log) == 1                                   # nothing else follows the lost key
    log.clear()
    with pytest.raises(inputs.InputNotDelivered):
        inputs.vtext("412", hwnd=42)
    assert len(log) == 1
    # a tab that closed itself with the key is not an error; nor is a native app busy in its own key handler
    inputs._u32.IsWindow = lambda h: 0
    inputs.vkey("ctrl+w", hwnd=42)
    _fake_keys(monkeypatch, "Notepad", answer=0)
    inputs.vkey("ctrl+s", hwnd=42)


def test_two_sessions_take_turns_on_one_ui_thread(monkeypatch):
    import threading
    import time
    from types import SimpleNamespace
    tid = 900000 + inputs.os.getpid()
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(GetWindowThreadProcessId=lambda h, p: tid))
    log, entered = [], threading.Event()

    def other():
        with inputs._ui_turn(8):
            entered.set()
            log.append("other in")
            time.sleep(0.2)
            log.append("other out")
    t = threading.Thread(target=other)
    t.start()
    entered.wait(2)
    with inputs._ui_turn(9):
        with inputs._ui_turn(9):                          # Enter inside a text: same session, no waiting for itself
            log.append("me")
    t.join()
    assert log == ["other in", "other out", "me"]


def test_page_focus_comes_back_when_another_window_of_the_browser_took_it(monkeypatch):
    from types import SimpleNamespace
    focus, sent = [9], []

    def info(tid, p):
        p._obj.hwndFocus = focus[0]
        return 1
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_last_input_tick", lambda: 5)
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, GetForegroundWindow=lambda: 77, GetWindowThreadProcessId=lambda h, p: 1 if h != 77 else 2,
        GetGUIThreadInfo=info, SendMessageTimeoutW=lambda h, m, *a: sent.append((h, m)) or 1))
    monkeypatch.setattr(inputs, "fake_active", {9})
    monkeypatch.setattr(inputs, "_fake_active_state", {9: (77, 5)})
    inputs._page_focus(9)
    assert sent == []
    focus[0] = 10                                         # another session's window of the same browser
    inputs._page_focus(9)
    assert sent == [(9, 0x0006)]


def _beside(monkeypatch):
    """Window 9 is worked on; 77 is the user's window of the same browser (same UI thread) and is in front; 88 is
    another program. log: (how, hwnd, msg, was it marked as a child window at that moment)."""
    from types import SimpleNamespace
    style, log, tids, front = {9: 0x16CF0000, 77: 0x16CF0000}, [], {9: 2, 77: 2, 88: 3}, [77]
    child = lambda h: bool(style[h] & 0x40000000)
    monkeypatch.setattr(inputs, "check", None)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_client_lp", lambda *a: 0)
    monkeypatch.setattr(inputs, "fake_active", set())
    monkeypatch.setattr(inputs, "_fake_active_state", {})
    monkeypatch.setattr(inputs, "_last_input_tick", lambda: 1)
    monkeypatch.setattr(inputs, "_lost_focus", lambda r: False)
    monkeypatch.setattr(inputs, "sleep", lambda s: None)
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, GetForegroundWindow=lambda: front[0], IsHungAppWindow=lambda h: 0,
        GetWindowThreadProcessId=lambda h, p: tids[h], GetWindowLongW=lambda h, i: style[h],
        SetWindowLongW=lambda h, i, v: style.__setitem__(h, v),
        PostMessageW=lambda h, m, *a: log.append(("post", h, m, child(h))) or 1,
        SendMessageTimeoutW=lambda h, m, *a: log.append(("send", h, m, child(h))) or 1))
    return style, log, front


def test_the_page_hears_it_is_active_beside_the_users_window_without_taking_the_front(monkeypatch):
    style, log, front = _beside(monkeypatch)
    inputs._page_focus(9)
    assert log == [("send", 9, 6, True)] and style[9] == 0x16CF0000      # heard it as a child, a normal window again
    front[0] = 88                                                        # the user is in another program: as always
    inputs._page_focus(9)
    assert log[-1] == ("send", 9, 6, False) and style[9] == 0x16CF0000


def test_a_click_beside_the_users_window_is_handled_while_it_cannot_take_the_front(monkeypatch):
    style, log, front = _beside(monkeypatch)
    inputs._click_at(9, 5, 5, "left", 1, 0)
    log[:] = [x for x in log if x[2]]                                    # without the waits for the queue (WM_NULL)
    assert log == [("send", 9, 0x0006, True), ("post", 9, 0x0200, False), ("send", 9, 0x0201, True),
                   ("post", 9, 0x0202, False)]                           # the button up needs a normal owner window
    assert style[9] == 0x16CF0000
    front[0] = 88
    log.clear()
    inputs._click_at(9, 5, 5, "left", 1, 0)
    assert [x for x in log if x[2] == 0x0201] == [("post", 9, 0x0201, False)]


def test_a_double_click_beside_the_users_window_keeps_its_order(monkeypatch):
    _, log, _ = _beside(monkeypatch)
    inputs._click_at(9, 5, 5, "left", 2, 0)
    presses = [(how, m) for how, _, m, _ in log if m in (0x0201, 0x0202, 0x0203)]
    # a sent message overtakes a posted one: the first button up has to be sent too
    assert presses == [("send", 0x0201), ("send", 0x0202), ("send", 0x0203), ("post", 0x0202)]


def test_two_clicks_beside_the_users_window_keep_their_order_on_a_busy_page(monkeypatch):
    _beside(monkeypatch)
    queue, done = [], []

    def send(h, m, *a):  # Windows hands over sent messages first; each answer lets the thread take one posted message
        if m:
            done.append(m)
        elif queue:
            done.append(queue.pop(0))
        return 1
    monkeypatch.setattr(inputs, "_pointer_queue", {})
    monkeypatch.setattr(inputs._u32, "PostMessageW", lambda h, m, *a: queue.append(m) or 1)
    monkeypatch.setattr(inputs._u32, "SendMessageTimeoutW", send)
    inputs._click_at(9, 5, 5, "left", 1, 0)
    inputs._click_at(9, 50, 5, "left", 1, 0)
    assert [m for m in done + queue if m != 6] == [0x200, 0x201, 0x202] * 2


def test_an_open_list_is_clicked_without_telling_it_that_it_is_active(monkeypatch):
    _, log, _ = _beside(monkeypatch)
    inputs._click_at(9, 5, 5, "left", 1, 0, activate=False)
    assert not [x for x in log if x[2] == 0x0006]


def test_typing_beside_the_users_window_does_not_repeat_the_focus_for_every_letter(monkeypatch):
    _, log, front = _beside(monkeypatch)
    inputs._keep_page_focus(9)
    inputs._keep_page_focus(9)
    assert log == [("send", 9, 6, True)]                                 # once, and never with the real focus
    front[0] = 88
    inputs._keep_page_focus(9)
    assert len(log) == 2                                                 # the window in front changed: tell it again


def test_window_is_normal_again_when_the_click_is_stopped_halfway(monkeypatch):
    style, _, _ = _beside(monkeypatch)

    def stop(*a):
        raise KeyboardInterrupt
    monkeypatch.setattr(inputs._u32, "SendMessageTimeoutW", stop)
    for act in (lambda: inputs._tell_active(9, beside=True), lambda: inputs._press(9, 0x0201, 1, 0)):
        with pytest.raises(KeyboardInterrupt):
            act()
        assert style[9] == 0x16CF0000


def test_a_hung_window_is_never_marked_as_a_child(monkeypatch):
    _, log, _ = _beside(monkeypatch)
    monkeypatch.setattr(inputs._u32, "IsHungAppWindow", lambda h: 1)
    inputs._press(9, 0x0201, 1, 0)
    assert log == [("post", 9, 0x0201, False)]


@pytest.mark.parametrize("key, bubble, goes_to", [("esc", 91, 91), ("Escape", 91, 91), ("esc", 0, 42), ("f5", 91, 42)])
def test_escape_closes_the_open_bubble_and_other_keys_go_to_the_page(monkeypatch, key, bubble, goes_to):
    """The bubble has the keyboard: Escape sent to the browser window never closed it, and it kept the front."""
    posted, told = [], []

    class U:
        GetAncestor = staticmethod(lambda h, f: 42 if f == 3 else h)
        GetWindowThreadProcessId = staticmethod(lambda h, p: 7)
        IsWindowVisible = staticmethod(lambda h: 1)
        GetAsyncKeyState = staticmethod(lambda vk: 0)
        GetForegroundWindow = staticmethod(lambda: 5)
        MapVirtualKeyW = staticmethod(lambda vk, t: 1)
        PostMessageW = staticmethod(lambda h, m, w, l: posted.append((h, m)))
        SendMessageTimeoutW = staticmethod(lambda h, m, *a: m and posted.append((h, m)) or 1)

        @staticmethod
        def GetGUIThreadInfo(tid, p):
            p._obj.hwndActive = bubble or 42
            return 1
    monkeypatch.setattr(inputs, "_u32", U)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "_page_focus", lambda h: told.append(h))
    inputs._vkey_at(42, key, 1)
    assert [x for x in posted if x[1] != 0x0102] == [(goes_to, 0x0100), (goes_to, 0x0101)]
    assert told == ([] if goes_to == 91 else [42])  # telling the browser window it is active would move the front


def _slow_window():
    """A real, never shown window of a Chromium-like class whose thread stalls on WM_APP -> (hwnd, messages, close)."""
    import ctypes
    import threading
    from ctypes import wintypes as W
    u = ctypes.WinDLL("user32", use_last_error=True)
    proc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

    class WNDCLASS(ctypes.Structure):
        _fields_ = [("style", W.UINT), ("proc", proc_t), ("a", ctypes.c_int), ("b", ctypes.c_int), ("inst", W.HINSTANCE),
                    ("icon", W.HANDLE), ("cur", W.HANDLE), ("br", W.HANDLE), ("menu", W.LPCWSTR), ("name", W.LPCWSTR)]
    u.DefWindowProcW.argtypes, u.DefWindowProcW.restype = (W.HWND, W.UINT, W.WPARAM, W.LPARAM), ctypes.c_ssize_t
    u.CreateWindowExW.argtypes = (W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, *[ctypes.c_int] * 4, W.HWND, W.HMENU,
                                  W.HINSTANCE, W.LPVOID)
    u.CreateWindowExW.restype = W.HWND
    u.PostMessageW.argtypes = (W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    log, box, ready = [], {}, threading.Event()

    def proc(h, m, wp, lp):
        if m == 0x8000:
            inputs.time.sleep(0.15)
            return 0
        if m == 0x0010:
            u.PostQuitMessage(0)
            return 0
        if 0x0100 <= m <= 0x0109 or 0x0201 <= m <= 0x0209:
            log.append((m, wp))
            return 0
        return u.DefWindowProcW(h, m, wp, lp)

    def pump():
        name = f"Chrome_WidgetWin_test{threading.get_ident()}"
        cls = WNDCLASS(proc=proc_t(proc), name=name)
        u.RegisterClassW(ctypes.byref(cls))
        box["h"], box["cls"] = u.CreateWindowExW(0, name, None, 0x80000000, 0, 0, 10, 10, None, None, None, None), cls
        ready.set()
        msg = W.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        u.DestroyWindow(W.HWND(box["h"]))
    t = threading.Thread(target=pump, daemon=True)
    t.start()
    assert ready.wait(5) and box["h"]

    def close():
        u.PostMessageW(box["h"], 0x0010, 0, 0)
        t.join(5)
    return box["h"], log, lambda: u.PostMessageW(box["h"], 0x8000, 0, 0), close


def test_keys_and_text_never_overtake_earlier_keys_or_clicks_on_a_busy_chromium(monkeypatch):
    monkeypatch.setattr(inputs, "_page_focus", lambda h, force=False: None)
    monkeypatch.setattr(inputs, "_keep_page_focus", lambda h: None)
    monkeypatch.setattr(inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(inputs, "check", None)
    h, log, stall, close = _slow_window()
    try:
        stall()
        inputs.vkey("down", hwnd=h)
        inputs.vkey("enter", hwnd=h)
        assert log == [(0x100, 0x28), (0x101, 0x28), (0x100, 0x0D), (0x102, 0x0D), (0x101, 0x0D)]
        log.clear()
        stall()
        with inputs._ui_turn(h):
            inputs._click_at(h, 5, 5, "left", 1, 0)
        inputs.vtext("a", hwnd=h)
        assert [m for m, _ in log] == [0x201, 0x202, 0x102]     # the click moves the focus before the text arrives
        log.clear()
        inputs.vkey("a", hwnd=h)                                # a sent letter still types, once
        assert log == [(0x100, 0x41), (0x102, ord("a")), (0x101, 0x41)]
    finally:
        close()


def test_a_plain_key_for_a_win32_app_goes_through_its_message_loop_while_the_user_holds_shift(monkeypatch):
    log = _fake_keys(monkeypatch, "Edit")
    inputs._u32.GetAsyncKeyState = lambda vk: 0x8000 if vk in (0x10, 0xA0) else 0
    inputs.vkey("tab", hwnd=42)                 # sent straight to the control it neither moves the focus nor...
    assert log == [("posted", 0x100, 9), ("posted", 0x101, 9)]


def test_a_ctrl_letter_reaches_a_classic_edit_as_its_control_character(monkeypatch):
    """Seen in a real Edit: Ctrl+V does nothing as a key. It pastes at the character that the app's message loop makes of
    it, and a sent key does not pass through that loop. Other controls act on the key: with both they would paste twice."""
    for cls, chars in (("Edit", [0x16]), ("WindowsForms10.EDIT.app.0.1", [0x16]), ("RichEdit20W", []), ("Scintilla", [])):
        for spec, want in (("ctrl+v", chars), ("ctrl+shift+v", []), ("alt+v", []), ("ctrl+f5", []), ("ctrl+enter", [])):
            sent = []

            class Fake:
                def __getattr__(self, name):
                    return lambda *a: 0 if name == "GetForegroundWindow" else 1

                def SendMessageTimeoutW(self, h, msg, wp, *a):
                    sent.append((msg, wp))
                    return 1
            monkeypatch.setattr(inputs, "_u32", Fake())
            monkeypatch.setattr(inputs, "_vk_of", lambda k: (ord("V"), 0x2F) if k == "v" else (0x74, 0x3F))
            monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
            monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
            monkeypatch.setattr(inputs, "_class_name", lambda h: cls)
            inputs._vkey_at(42, spec, 1)
            assert [w for m, w in sent if m == 0x0102] == want, (cls, spec)


def test_a_shortcut_that_is_no_editing_one_leaves_the_text_of_a_classic_edit_alone(monkeypatch):
    """The control characters of h, i, j and m are Backspace, Tab, line feed and Enter."""
    for letter in "BHIJM":
        sent = []

        class Fake:
            def __getattr__(self, name):
                return lambda *a: 0 if name == "GetForegroundWindow" else 1

            def SendMessageTimeoutW(self, h, msg, *a):
                sent.append(msg)
                return 1
        monkeypatch.setattr(inputs, "_u32", Fake())
        monkeypatch.setattr(inputs, "_vk_of", lambda k: (ord(letter), 0x23))
        monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
        monkeypatch.setattr(inputs, "_page_focus", lambda h: None)
        monkeypatch.setattr(inputs, "_class_name", lambda h: "Edit")
        inputs._vkey_at(42, f"ctrl+{letter.lower()}", 1)
        assert sent and 0x0102 not in sent, letter

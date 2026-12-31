"""The user is in another window of the same browser: a bubble or a page load would take their keystrokes."""
import ctypes
from types import SimpleNamespace

import pytest

import winhands
from winhands import inputs, uia

B, FRONT = 9, 77  # the window winhands works on, and the one of the user
RECT = (10, 200, 60, 220)


def _desk(monkeypatch, name, role, frame=False, beside=True, popup=None):
    sent = []
    rec = {"hwnd": B, "name": name, "role": role, "rect": RECT, "frame": frame, "popup": popup, "children": []}
    d = uia.Desk.__new__(uia.Desk)
    d.stop, d.confirmed, d.ghosts, d.detached = (lambda: None), False, {}, {}
    d.flat = {B: [{"role": "document", "name": "", "rect": (0, 220, 900, 900)}]}
    for n, f in {"_id": lambda i, *a: 1, "_checked": lambda i: (rec, rec), "_live": lambda r: rec,
                 "_reset_wake": lambda h: None, "_scroll_if_clipped": lambda r, live, cy, **k: live,
                 "_row_center": lambda r, live: (35, 210), "_drop_list": lambda r: None, "_ctl": lambda r: None,
                 "_viewport_y": lambda r, live: None, "_is_covered_bg": lambda h: True,
                 "_is_strip_tab": lambda h, y: role == "tab item"}.items():
        monkeypatch.setattr(d, n, f, raising=False)
    monkeypatch.setattr(uia.Desk, "_beside_user", staticmethod(lambda h: beside))
    monkeypatch.setattr(winhands.desk_tree, "stale_reason", lambda *a, **k: None)
    monkeypatch.setattr(winhands.desk_mouse, "stale_reason", lambda *a, **k: None)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "_child_target", lambda h, *a: h)
    monkeypatch.setattr(inputs, "check", None)

    def vclick(*a, **k):
        inputs._look()
        sent.append(a[:2])
    monkeypatch.setattr(inputs, "vclick_at", vclick)
    return d, sent, rec


class Clock:
    def __init__(self, monkeypatch, idle):
        """idle(t): seconds since the user's last input, at time t."""
        self.t, self.looks = 0.0, 0
        monkeypatch.setattr(inputs.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(inputs.time, "sleep", lambda s: setattr(self, "t", self.t + s))

        def now(_):
            self.looks += 1
            return idle(self.t)
        monkeypatch.setattr(inputs.RealInput, "idle", now)


@pytest.mark.parametrize("act", ["click", "action"])
def test_a_browser_button_that_opens_a_bubble_is_refused(monkeypatch, act):
    d, sent, _ = _desk(monkeypatch, "Ver informacion del sitio", "button", frame=True)
    Clock(monkeypatch, lambda t: 99)  # not even in a pause: the bubble stays open
    with pytest.raises(inputs.UserInFront, match="another window of the same browser.*Nothing was done"):
        getattr(d, act)(1)
    assert sent == []


@pytest.mark.parametrize("name, role, frame, popup, beside", [
    ("Ver informacion del sitio", "button", True, None, False),  # no window of the user beside it
    ("Guardar", "button", False, None, True),                    # a button of the page
    ("Bloquear", "button", True, 55, True),                      # inside a bubble that is already open
    ("Texto", "text", False, None, True),
])
def test_other_clicks_neither_wait_nor_look(monkeypatch, name, role, frame, popup, beside):
    d, sent, _ = _desk(monkeypatch, name, role, frame, beside, popup)
    monkeypatch.setattr(winhands.winapi._u32, "IsWindow", lambda h: 1, raising=False)
    c = Clock(monkeypatch, lambda t: 0)  # the user never stops typing
    d.click(1)
    assert sent == [(35, 210)] and c.looks == 0 and c.t == 0


@pytest.mark.parametrize("name, role, frame", [("Enlace", "hyperlink", False), ("Volver a cargar", "button", True),
                                               ("Nueva pestaña", "button", True),
                                               ("Correo", "tab item", True)])
def test_a_page_load_waits_for_a_pause_of_the_user(monkeypatch, name, role, frame):
    d, sent, _ = _desk(monkeypatch, name, role, frame)
    c = Clock(monkeypatch, lambda t: max(0, t - 3))  # they type until second 3
    d.click(1)
    assert sent == [(35, 210)] and 4.4 < c.t < 4.7


def test_the_button_of_an_alert_waits_and_is_not_refused(monkeypatch):
    """It belongs to the browser too, but it lies over the page, and the page is stuck until it is pressed."""
    d, sent, _ = _desk(monkeypatch, "Aceptar", "button", frame=True)
    d.flat[B][0]["rect"] = (0, 90, 900, 900)
    c = Clock(monkeypatch, lambda t: t)
    d.click(1)
    assert sent == [(35, 210)] and 1.4 < c.t < 1.7


def test_a_user_who_does_not_stop_gets_a_clear_refusal(monkeypatch):
    d, sent, _ = _desk(monkeypatch, "Enlace", "hyperlink")
    c = Clock(monkeypatch, lambda t: 0.1)
    with pytest.raises(inputs.UserInFront, match="did not click 'Enlace'.*Nothing was done; try again"):
        d.click(1)
    assert sent == [] and 9.9 < c.t < 10.2


def test_it_looks_again_right_before_acting(monkeypatch):
    d, sent, rec = _desk(monkeypatch, "Enlace", "hyperlink")
    c = Clock(monkeypatch, lambda t: 0)
    looks = iter([9, 0.1])  # a pause, and a key just before the click
    monkeypatch.setattr(inputs.RealInput, "idle", lambda self: next(looks, 9))
    seen = []
    monkeypatch.setattr(d, "_live", lambda r: seen.append(1) or rec)
    d.click(1)
    assert sent == [(35, 210)] and seen == [1] and inputs.ready is None  # checked the target again; clicked once


def test_a_target_that_changed_during_the_wait_is_not_clicked(monkeypatch):
    d, sent, _ = _desk(monkeypatch, "Enlace", "hyperlink")
    Clock(monkeypatch, lambda t: t)
    monkeypatch.setattr(d, "_live", lambda r: None)
    monkeypatch.setattr(winhands.desk_tree, "stale_reason", lambda rec, live, **k: "element gone" if live is None else None)
    monkeypatch.setattr(winhands.desk_mouse, "stale_reason", lambda rec, live, **k: "element gone" if live is None else None)
    with pytest.raises(winhands.common.StaleTarget):
        d.click(1)
    assert sent == []


def test_the_address_bar_is_refused_beside_the_user(monkeypatch):
    d, sent, rec = _desk(monkeypatch, "Barra de direcciones y de busqueda", "edit", frame=True)
    monkeypatch.setattr(d, "_top_of", lambda r: SimpleNamespace(NativeWindowHandle=B), raising=False)
    monkeypatch.setattr(d, "_chat_guard", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(uia.Desk, "_is_address_bar", staticmethod(lambda r: True))
    for f in ("vkey", "vtext"):
        monkeypatch.setattr(inputs, f, lambda *a, **k: sent.append(a))
    with pytest.raises(inputs.UserInFront, match="address bar needs the keyboard.*Nothing was done"):
        d.type("https://a.example", id=1, enter=True)
    assert sent == []


def test_browser_shortcuts_wait_too(monkeypatch):
    d, sent, _ = _desk(monkeypatch, "", "button")
    bar = [{"role": "button", "name": "Volver a cargar", "rect": RECT}]
    monkeypatch.setattr(winhands.desk_tree, "flatten", lambda t: bar)
    monkeypatch.setattr(winhands.desk_browser, "flatten", lambda t: bar)
    monkeypatch.setattr(d, "_tree", lambda *a: {"role": "window", "children": []}, raising=False)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda p: "brave.exe")
    w = SimpleNamespace(NativeWindowHandle=B, ProcessId=1)
    c = Clock(monkeypatch, lambda t: t)
    assert d._browser_key(w, "f5") and sent == [(35, 210)] and 1.4 < c.t < 1.7
    Clock(monkeypatch, lambda t: 0)
    with pytest.raises(inputs.UserInFront, match="did not send 'f5'"):
        d._browser_key(w, "f5")
    assert len(sent) == 1


@pytest.mark.parametrize("fg, owner, thread, user, exe, want", [
    (FRONT, FRONT, 5, True, "brave.exe", True), (FRONT, FRONT, 6, True, "brave.exe", False),
    (B, B, 5, True, "brave.exe", False), (91, B, 5, True, "brave.exe", False),  # its own window, its own bubble
    (91, FRONT, 5, True, "brave.exe", True), (FRONT, FRONT, 5, False, "brave.exe", False),  # not in view
    (FRONT, FRONT, 5, True, "slack.exe", False), (0, 0, 5, True, "brave.exe", False)])
def test_when_the_user_is_beside(monkeypatch, fg, owner, thread, user, exe, want):
    calls = SimpleNamespace(GetForegroundWindow=lambda: fg, GetAncestor=lambda h, f: owner if h == fg else h,
                            GetWindowThreadProcessId=lambda h, p: 5 if h == B else thread)
    monkeypatch.setattr(winhands.winapi, "_u32", calls)
    monkeypatch.setattr(inputs, "_u32", calls)
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: user)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda p: exe)
    assert uia.Desk._beside_user(B) is want


def test_only_the_real_keyboard_and_mouse_count(monkeypatch):
    now, sys_idle = [100.0], [0.2]
    monkeypatch.setattr(inputs.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(inputs, "user_idle", lambda: sys_idle[0])
    monkeypatch.setattr(inputs.RealInput, "_listen", lambda self: (setattr(self, "on", True), self._set.set()))
    with inputs.RealInput() as r:
        assert r.idle() == pytest.approx(0.2)  # whose it was is not known: the user's
        now[0] += 2
        r.event(injected=True)  # an agent sent a key: Windows counts it, we do not
        sys_idle[0] = 0
        assert r.idle() == pytest.approx(2.2)
        r.event(injected=False)
        assert r.idle() == 0
        now[0] += 5  # recent input that the hooks never heard: they were dropped
        assert r.idle() == 0


def test_without_hooks_any_input_counts(monkeypatch):
    monkeypatch.setattr(inputs, "user_idle", lambda: 0.3)
    monkeypatch.setattr(inputs.RealInput, "_listen", lambda self: self._set.set())
    with inputs.RealInput() as r:
        assert r.idle() == 0.3


def test_no_hook_while_nobody_touches_anything(monkeypatch):
    monkeypatch.setattr(inputs, "user_idle", lambda: 60.0)
    monkeypatch.setattr(inputs.RealInput, "_listen", lambda self: pytest.fail("installed a hook"))
    with inputs.RealInput() as r:
        assert r.idle() == 60


@pytest.mark.parametrize("flags, kind, mine", [(0x10, "key", False), (0, "key", True), (1, "mouse", False),
                                               (0, "mouse", True)])
def test_the_hooks_tell_injected_input_apart(monkeypatch, flags, kind, mine):
    procs, heard = {}, []
    fake = SimpleNamespace(
        SetWindowsHookExW=lambda k, p, m, t: procs.setdefault({13: "key", 14: "mouse"}[k], p) and k,
        CallNextHookEx=lambda *a: 0, UnhookWindowsHookEx=lambda h: heard.append(h), PeekMessageW=lambda *a: 0,
        GetCurrentThreadId=lambda: 7, GetModuleHandleW=lambda n: 0, PostThreadMessageW=lambda *a: 1)
    r = inputs.RealInput().__enter__()
    r.last = r.heard = -1.0

    def pump(*a):
        ev = (ctypes.wintypes.DWORD * 6)()
        ev[2 if kind == "key" else 3] = flags
        procs[kind](0, 0x100, ctypes.addressof(ev))
        return 0
    fake.GetMessageW = pump
    monkeypatch.setattr(inputs, "_hooks", fake)
    r._listen()
    assert (r.last > 0) is mine and r.heard > 0 and heard == [13, 14]  # and both hooks removed


def test_a_target_that_moved_during_the_wait_is_not_clicked(monkeypatch):
    d, sent, rec = _desk(monkeypatch, "Enlace", "hyperlink")
    Clock(monkeypatch, lambda t: t)
    monkeypatch.setattr(d, "_live", lambda r: dict(rec, rect=(10, 400, 60, 420)))  # a banner loaded above it
    with pytest.raises(winhands.common.StaleTarget, match="moved"):
        d.click(1)
    assert sent == []


def test_a_hook_thread_that_starts_late_leaves_no_hook(monkeypatch):
    fake = SimpleNamespace(PeekMessageW=lambda *a: 0, GetCurrentThreadId=lambda: 7, GetModuleHandleW=lambda n: 0,
                           PostThreadMessageW=lambda *a: 1, SetWindowsHookExW=lambda *a: pytest.fail("installed a hook"))
    monkeypatch.setattr(inputs, "_hooks", fake)
    with inputs.RealInput() as r:
        pass
    r._listen()


def test_a_window_left_marked_by_a_dead_session_is_a_normal_one_again(monkeypatch):
    """The server was killed inside _as_child(): real windows, one of a dead session and one of a live one."""
    u = ctypes.WinDLL("user32")
    u.CreateWindowExW.restype = ctypes.c_void_p
    u.CreateWindowExW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32] + [ctypes.c_int] * 4 \
        + [ctypes.c_void_p] * 4
    u.DestroyWindow.argtypes = [ctypes.c_void_p]
    hs = [u.CreateWindowExW(0, "STATIC", "winhands test", 0x80000000, 0, 0, 9, 9, None, None, None, None) for _ in "ab"]
    style = lambda h: winhands.winapi._u32.GetWindowLongW(h, -16) & 0x40000000
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: pid == 222)
    try:
        for h, pid in zip(hs, (111, 222)):
            monkeypatch.setattr(inputs.os, "getpid", lambda pid=pid: pid)
            mark = inputs._as_child(h)
            mark.__enter__()
            assert style(h)
            if h == hs[0]:
                killed = mark  # never leaves
        winhands.parking.free_children()
        assert not style(hs[0]) and style(hs[1])
        mark.__exit__(None, None, None)
        assert not style(hs[1]) and not any(winhands.winapi._mu.GetPropW(h, inputs.MARKED) for h in hs)
    finally:
        for h in hs:
            u.DestroyWindow(h)


def test_the_hooks_are_gone_before_the_action_goes_on(monkeypatch):
    posted = []
    monkeypatch.setattr(inputs, "_hooks", SimpleNamespace(PostThreadMessageW=lambda *a: posted.append(a)))
    monkeypatch.setattr(inputs.RealInput, "idle", lambda self: setattr(self, "tid", 7) or 9)

    def act():
        inputs._look()
        assert posted == [(7, 0x0012, 0, 0)]  # the rest of it can take many seconds
    inputs.in_user_pause("x", act)
    assert len(posted) == 1


@pytest.mark.parametrize("window, name, picked", [("list", "Dos", ["Dos"]), ("list", "Uno", None), ("bubble", "Dos", []),
                                                  ("titled", "Dos", []), ("", "Dos", [])])
def test_an_option_whose_list_is_not_under_its_box_is_picked_with_the_keys(monkeypatch, window, name, picked):
    """A parked window: the list opens at the edge of a monitor, far from its box. A click would only close it."""
    d, sent, rec = _desk(monkeypatch, name, "list item")
    keys, option = [], lambda n: SimpleNamespace(Name=n, IsEnabled=True)
    monkeypatch.setattr(d, "_drop_list", lambda r: {"rect": (300, 180, 400, 200)})
    monkeypatch.setattr(d, "_own_options", lambda c: [option(n) for n in ("Uno", "Dos", "Uno")], raising=False)
    monkeypatch.setattr(d, "_pick_with_keys", lambda box, own, hit: box["hwnd"] and keys.append(hit.Name), raising=False)
    monkeypatch.setattr(winhands.winapi, "_owned", lambda h: [55] if window else [])
    monkeypatch.setattr(winhands.winapi, "_popup_owner", lambda h: B)
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "This file wants to" if window == "titled" else "")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindowVisible=lambda h: 1, IsWindow=lambda h: 1,
        GetWindowLongW=lambda h, i: 0x00200080 if window == "bubble" else 0x08200080,
        GetWindowRect=lambda h, p: setattr(p._obj, "right", 120) or setattr(p._obj, "bottom", 90) or 1))
    if picked is None:  # two options with that name
        with pytest.raises(winhands.common.StaleTarget, match="set_value"):
            d.click(1)
        assert keys == sent == []
    else:
        d.click(1)
        assert keys == picked and sent == ([] if picked else [(35, 210)])  # no window: a list drawn by the page

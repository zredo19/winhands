"""The guard of the user's focus: gives the front back when a driven window takes it, and sees when the user picks one."""
import collections, ctypes, ctypes.wintypes, threading, time

from . import browser, inputs, parking, winapi

_W = ctypes.wintypes
_PICKED = "winhands-picked"  # window property every session can read: when the user picked that window


def _tell_picked(h):
    winapi._mu.SetPropW(h, _PICKED, int(time.monotonic() * 1000) & 0x7FFFFFFF | 1)


def _forget_picked(h):
    winapi._mu.RemovePropW(h, _PICKED)


def _told_picked(h, secs=5.0):
    """Did a guard, of this or another session, just see the user pick window `h`?"""
    t = winapi._mu.GetPropW(h, _PICKED) or 0
    return bool(t) and ((int(time.monotonic() * 1000) | 1) - t) & 0x7FFFFFFF < secs * 1000


PICK_IDLE = 1.5  # s: on a loaded PC the foreground event arrives well after the click that caused it


def _is_switcher(h):
    """The taskbar, its thumbnails or the task switcher (any window of the shell but a folder)."""
    root = winapi._u32.GetAncestor(h, 2) or h
    cls = winapi._class_name(root)
    return cls in winapi.SWITCHERS or (cls not in ("CabinetWClass", "#32770") and winapi._exe(winapi._pid(root)).lower() == "explorer.exe")


LENT_MAX = 30.0  # seconds a browser bubble may hold the front while no window is in view
DEBUG_FOCUS = False  # trace every foreground event the guard sees


class FocusGuard:
    """Safety net for "never take the user's screen". While winhands acts, a window of an app it drives that comes
    to the front without the user clicking it (an app activating itself, a UIA call, a dialog) hands the foreground
    straight back to the window the user had in front. The user switching windows is followed, never fought.
    Out-of-context WinEvent hook (EVENT_SYSTEM_FOREGROUND): no input hook, no DLL."""

    def __init__(self, desk):
        self.desk, self.user, self.until, self.gave, self.hwnds = desk, 0, 0.0, [], set()
        self.trace = collections.deque(maxlen=60)  # (time, hwnd, decision): what the guard saw and did
        self.thread = self.tid = None
        self.ready = threading.Event()
        self._proc = winapi._WINEVENTPROC(self._event)
        self._min_proc = winapi._WINEVENTPROC(self._min_event)
        self._move_proc = winapi._WINEVENTPROC(self._move_event)
        self.hk_vk, self._busy, self.block_f22 = 0, False, True
        self._gil_held = False
        self.prev, self.target = 0, 0
        self._last_cursor = None
        self._cursor_moved = 0.0
        self._lbtn_t = 0.0
        self._alt_t = 0.0
        self._kbd_switch_t = 0.0
        self._switch_click_t = -9.0  # when the user last pressed the mouse on the taskbar or a thumbnail
        self._user_min_t = 0.0     # when the user last minimized the window they had in front
        self._user_min_h = 0       # which one it was
        self.done_grace = False    # True only during the short post-done() tail, NEVER between active steps
        self._retry_t = 0.0        # when to try again to give the front back (0: nothing pending)
        self._outside = 0          # last window in front that this session does not drive
        self._lent = 0             # window that had the front when a bubble of a driven window took it
        self._lent_retry = 0.0     # a failed return is not tried again before this
        self._lent_end = 0.0       # when it goes back even if the bubble is still open
        self._stray = None         # (hwnd, when to look, give up at): browser window that came up maybe out of view
        self.on_stray = None       # on_stray(hwnd): the user picked a window that shows only a sliver
        self.on_summon = None      # on_summon(hwnd): the user picked a parked window (server unparks it)
        self.on_minimize = None    # on_minimize(hwnd): the user minimized a driven window (server ghosts it)
        self.on_reveal = None      # on_reveal(hwnd): the user minimized/moved/closed covering window (reveal shielded ghosts)
        self.on_background = None  # on_background(hwnd): user switched away from a driven Chromium window (keep awake)
        self.on_visibility = None  # on_visibility(hwnd) or on_visibility(): foreground/minimize/movesize changed

    def _notify_visibility(self, hwnd=0):
        cb = self.on_visibility
        if not cb:
            return
        try:
            cb(hwnd)
        except TypeError:
            try:
                cb()
            except Exception:
                pass
        except Exception:
            pass

    def _poll_switch_keys(self, now=None):
        """Track recent keyboard window-switching chords (Alt+Tab, Alt+Esc, Win+Tab, Win+1..9).
        Ignores Spanish AltGr (VK_RMENU) and non-switching Win shortcuts like Win+Shift+S / Win+V."""
        gaks = getattr(winapi._u32, "GetAsyncKeyState", None)
        if not gaks:
            return False
        now = time.monotonic() if now is None else now
        try:
            ralt = bool(gaks(0xA5) & 0x8000)  # AltGr on non-US keyboards: never treat as Alt+Tab
            shift = bool(gaks(0x10) & 0x8000)
            win_s = (gaks(0x5B) & 0x8001) or (gaks(0x5C) & 0x8001)
            win_down = bool((gaks(0x5B) & 0x8000) or (gaks(0x5C) & 0x8000))
            win_sw = bool(win_s and not shift and (
                (gaks(0x09) & 0x8001) or any(gaks(vk) & 0x8001 for vk in range(0x31, 0x3A))
                or (win_down and not (gaks(0x53) & 0x8001) and not (gaks(0x56) & 0x8001) and not (gaks(0x44) & 0x8001))
            ))
            alt_s = 0 if ralt else (gaks(0xA4) or gaks(0x12))
            alt_down = bool(alt_s & 0x8000)
            alt_recent = bool(alt_s & 0x8001) or (now - self._alt_t < 0.4)
            if alt_s & 0x8001:
                self._alt_t = now
            tab_esc = bool((gaks(0x09) & 0x8001) or (gaks(0x1B) & 0x8001))
            if win_sw or (alt_recent and tab_esc) or (alt_down and (now - self._kbd_switch_t < 0.8)):
                self._kbd_switch_t = now
                return True
        except Exception:
            pass
        return (now - self._kbd_switch_t) < 0.6

    def _kbd_switched(self):
        now = time.monotonic()
        return self._poll_switch_keys(now)

    def _target_hwnd(self):
        d = self.desk() if callable(self.desk) else self.desk
        w = getattr(d, "win", None)
        try:
            return int(w.NativeWindowHandle) if w is not None else 0
        except Exception:
            return 0

    def arm(self, fg=None):
        """A run or observe starts: refresh what winhands drives and which window is the user's. A driven window
        found in front is never taken for the user's: it grabbed the screen after the last step, so the user's
        window gets it back now. While armed the guard also polls the foreground every 15 ms: restoring a
        Chromium window can activate it without any foreground WinEvent."""
        if time.monotonic() > self.until:
            self.hwnds = set()  # a new task: forget the windows of the last one
        self.target = self._target_hwnd()
        self.hwnds |= self._driven()
        fg = winapi._u32.GetForegroundWindow() if fg is None else fg
        root = (winapi._root_owner(fg) or fg) if fg else 0
        self.until = float("inf")
        self.done_grace = False
        pt = _W.POINT()
        if getattr(winapi._u32, "GetCursorPos", lambda *a: 0)(ctypes.byref(pt)):
            self._last_cursor = (pt.x, pt.y)
        gaks = getattr(winapi._u32, "GetAsyncKeyState", None)
        if gaks:
            for vk in (0x01, 0x5B, 0x5C, 0xA4, 0xA5, 0x12, 0x09, 0x1B, *range(0x31, 0x3A)):
                try:
                    gaks(vk)
                except Exception:
                    pass
        if root and root in self.hwnds:
            if self.user and winapi._u32.IsWindow(self.user):
                self._give_back(fg)
        else:
            self._outside = fg
            if not self._follow(fg):
                self.user = 0
        if not self._gil_held:
            winapi._fast_gil(True)
            self._gil_held = True
        if (self.user or self.target or fg) and self.watch():
            self.ready.wait(1)
        elif self.tid:
            winapi._mu.PostThreadMessageW(self.tid, 0x0400, 0, 0)  # WM_USER: wake the loop so it starts polling

    def watch(self):
        """Start the guard's thread. It sleeps until a window comes to the front. True when it was not running."""
        if self.thread and self.thread.is_alive():
            return False
        self.ready.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-focus")
        self.thread.start()
        return True

    def disarm(self, grace=30.0, done=False):
        """A run ended: keep watching while the agent thinks between steps (Chromium activates itself seconds
        after the input that woke it). done() ends the task: then only a short tail (done=True)."""
        self.target = self._target_hwnd()
        self.hwnds |= self._driven()
        self.done_grace = bool(done)
        self.until = time.monotonic() + grace
        if self._gil_held:
            winapi._fast_gil(False)
            self._gil_held = False

    def _event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if DEBUG_FOCUS:
            self.trace.append((round(time.monotonic(), 3), hwnd, f"event busy={self._busy} user={self.user} "
                               f"until={round(self.until - time.monotonic(), 1)} driven={sorted(self.hwnds)}"))
        if self._busy:  # reclaiming pumps messages: a nested foreground event is the one we caused
            return
        try:
            self._note_stray(hwnd)
        except Exception:
            pass
        if self.user:
            fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
            if fg and (fg == self.user or winapi._root_owner(fg) == self.user):
                # Synthetic NotifyWinEvent(EVENT_SYSTEM_FOREGROUND) (e.g. Chromium reacting to WM_ACTIVATE):
                # real foreground never left the user's window.
                return
        self._busy = True
        try:
            self.check(hwnd)
        except Exception:
            pass
        finally:
            self._busy = False

    def _live_hwnds(self):
        """Driven hwnds including windows targeted/parked/detached mid-run (plain ints/sets only: safe from hook thread)."""
        d = self.desk() if callable(self.desk) else self.desk
        if not d:
            return self.hwnds
        live = set(getattr(d, "ghosts", ()) or ()) | set(getattr(d, "detached", ()) or ())
        wh = getattr(d, "_win_hwnd", 0) or 0
        if wh:
            live.add(wh)
        live |= set(getattr(d, "_driven_hwnds", ()) or ())
        return (self.hwnds | live) - ({self.user} if self.user else set())

    def _min_event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        """User minimized a window winhands is actively driving -> auto-park in Ghost Mode;
        user minimized their own covering front window -> reveal occlusion-shielded windows behind it."""
        if not hwnd or id_object != 0 or id_child != 0:
            return
        d = self.desk() if callable(self.desk) else self.desk
        if d and getattr(d, "_is_internal_min", lambda _: False)(hwnd):
            return
        winapi._mu.RemovePropW(hwnd, _PICKED)
        prev = getattr(self, "prev", 0)
        if (d and hwnd in (getattr(d, "ghosts", None) or ()) and self.on_summon
                and prev and hwnd in (prev, winapi._root_owner(prev))  # it had the foreground, or a bubble of it
                and inputs.user_idle() < PICK_IDLE and self._picked(0)):
            # A parked window had the foreground off-screen, so its taskbar button minimized it: the user clicked it
            # to see it, they cannot be minimizing a window that is not on their screen.
            self._hand_over(hwnd, "user picked a parked window that had the foreground")
            return
        if hwnd == self.user:
            self._user_min_t, self._user_min_h = time.monotonic(), hwnd
        if time.monotonic() > self.until:
            if d and hwnd in (getattr(d, "ghosts", None) or ()) and self.on_minimize:
                self.on_minimize(hwnd)  # still parked: left like this, Windows would open it off-screen
            return
        self._notify_visibility(hwnd)
        win_h = getattr(d, "_win_hwnd", 0) if d else 0
        if self.on_minimize and (hwnd in self._live_hwnds() or hwnd == self.target or (win_h and hwnd == win_h)):
            self.hwnds.add(hwnd)
            if self.user == hwnd:
                fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                self.user = fg if (fg and fg != hwnd and parking._user_window(fg)) else 0
            self.trace.append((round(time.monotonic(), 3), hwnd, "user minimized driven window -> ghost"))
            try:
                self.on_minimize(hwnd)
            except Exception:
                pass
            return
        has_occ = bool(d and getattr(d, "_occluded_ghosts", None))
        if self.on_reveal and (hwnd == self.user or has_occ):
            self.trace.append((round(time.monotonic(), 3), hwnd, "user minimized covering window -> reveal"))
            try:
                self.on_reveal(hwnd)
            except Exception:
                pass

    def _move_event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        """User moved or resized a window (e.g. dragged/un-maximized their covering window to see Brave beside it)."""
        if not hwnd or id_object != 0 or id_child != 0 or time.monotonic() > self.until:
            return
        self._notify_visibility(hwnd)
        d = self.desk() if callable(self.desk) else self.desk
        has_occ = bool(d and getattr(d, "_occluded_ghosts", None))
        if self.on_reveal and (hwnd == self.user or (self.user and winapi._root_owner(hwnd) == self.user) or has_occ):
            self.trace.append((round(time.monotonic(), 3), hwnd, "user moved/resized window -> reveal"))
            try:
                self.on_reveal(hwnd)
            except Exception:
                pass

    def _reclaim(self, u):
        """Chromium beats Windows' focus lock by sending itself a hotkey (the process that got the last input may
        set the foreground). The guard does the same to hand the screen back: it sends itself F24 (registered as
        its own hotkey: no app or game ever receives it), waits for the WM_HOTKEY, then sets the foreground."""
        if not self.hk_vk:
            return False
        ev = [inputs.INPUT(1, inputs._U(ki=inputs.KEYBDINPUT(self.hk_vk, 0, up, 0, 0))) for up in (0, 2)]
        inputs.last_tick[0] = inputs._k32.GetTickCount()  # user_idle() must not take this for the user
        try:
            inputs._raw(*ev)
        except OSError:
            return False  # Windows refuses input (locked PC, another desktop): that must not end the agent's step
        msg, end, got = ctypes.wintypes.MSG(), time.monotonic() + 0.1, False
        if not (self.thread and threading.get_ident() == self.thread.ident):
            time.sleep(0.03)  # the WM_HOTKEY lands on the guard's thread: our process got the input all the same
            end = 0
        while time.monotonic() < end:
            if winapi._u32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):  # WM_HOTKEY, PM_REMOVE
                got = True
                break
            winapi._u32.MsgWaitForMultipleObjects(0, None, False, 5, 0x0080)  # QS_HOTKEY: a sleep lasts 15 ms or more
        inputs.last_tick[0] = inputs._k32.GetTickCount()
        winapi._u32.SetForegroundWindow(u)
        return winapi._u32.GetForegroundWindow() == u

    def _driven(self):
        """Top-level windows winhands drives. Called from the run's thread only: the hook thread must not touch
        UI Automation (COM objects of another thread fail there, and the guard then mistook the app for the user)."""
        d = self.desk() if callable(self.desk) else self.desk
        hs = list(getattr(d, "ghosts", {}) or {}) + list(getattr(d, "detached", {}) or {})
        w = getattr(d, "win", None)
        fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
        fg_root = (winapi._root_owner(fg) or fg) if fg else 0
        try:  # include parked, minimized, or behind-the-user background targets (never the user's foreground window)
            if w is not None:
                h = w.NativeWindowHandle
                if h in hs or getattr(winapi._u32, "IsIconic", lambda _: 0)(h) or (fg_root and h != fg_root):
                    hs.append(h)
        except Exception:
            pass
        return {h for h in hs if h}

    def _picked(self, prev):
        """The window came up from the taskbar or the task switcher: the one in front just before was one of
        them, or the user actively moved/clicked the mouse on one (never merely resting the cursor over the
        taskbar while typing in another app)."""
        if prev and _is_switcher(prev):
            return True
        if self._clicked_switcher():
            return True
        pt = _W.POINT()
        if not winapi._u32.GetCursorPos(ctypes.byref(pt)):
            return False
        under = winapi._u32.WindowFromPoint(pt)
        if not (under and _is_switcher(under)):
            return False
        cur = (pt.x, pt.y)
        now = time.monotonic()
        if self._last_cursor is None:
            return True  # polling loop never ran (e.g. unit test / first event): trust switcher hit
        if cur != self._last_cursor:
            self._last_cursor = cur
            self._cursor_moved = now
            return True
        gaks = getattr(winapi._u32, "GetAsyncKeyState", None)
        if gaks:
            try:
                if gaks(0x01) & 0x8001:  # VK_LBUTTON currently down or pressed since last check
                    self._lbtn_t = now
                    return True
            except Exception:
                pass
        return (now - self._cursor_moved < 1.5) or (now - self._lbtn_t < 1.5)

    def _clicked_switcher(self):
        """The user pressed the mouse on the taskbar or a thumbnail a moment ago. The thumbnail is gone by the time
        its window comes up, and the cursor is over whatever was behind it: the loop notes the click as it happens."""
        return time.monotonic() - self._switch_click_t < PICK_IDLE

    def _note_click(self, now):
        """Loop: the left button is down."""
        self._lbtn_t = now
        if now - self._switch_click_t < 0.05:
            return
        pt = _W.POINT()
        if winapi._u32.GetCursorPos(ctypes.byref(pt)):
            under = winapi._u32.WindowFromPoint(pt)
            if under and _is_switcher(under):
                self._switch_click_t = now

    def _clicked_exposed(self, root, prev_user):
        """True when the user clicked directly on an exposed (on-screen, non-ghosted) driven window whose cursor
        lies OUTSIDE `prev_user`'s rect (e.g. user moved/un-maximized their front window aside to watch Brave)."""
        pt = _W.POINT()
        if not getattr(winapi._u32, "GetCursorPos", lambda *a: 0)(ctypes.byref(pt)):
            return False
        if prev_user:
            ur = ctypes.wintypes.RECT()
            if getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(prev_user, ctypes.byref(ur)):
                if ur.left <= pt.x < ur.right and ur.top <= pt.y < ur.bottom:
                    return False  # cursor was inside the user's covering window: never treat as clicking behind it
        under = getattr(winapi._u32, "WindowFromPoint", lambda *a: 0)(pt)
        if not under:
            return False
        under_root = winapi._root_owner(under) or under
        if under_root != root:
            return False
        now = time.monotonic()
        gaks = getattr(winapi._u32, "GetAsyncKeyState", None)
        if gaks:
            try:
                if gaks(0x01) & 0x8001:
                    self._lbtn_t = now
                    return True
            except Exception:
                pass
        return (now - self._lbtn_t) < 0.6

    def _note_stray(self, h):
        """A browser window came to the front: look at it again in a moment, in case it shows only a sliver. The wait
        lets a session give the foreground back first when the window came up because of an agent."""
        if not h or not self.on_stray or inputs.consent or inputs.user_idle() >= PICK_IDLE:
            return
        root = winapi._root_owner(h) or h
        if self._stray and self._stray[0] == root:
            return
        if (not winapi._class_name(root).startswith("Chrome_WidgetWin_") or not (winapi._u32.IsIconic(root) or parking._is_stray(root))
                or winapi._exe(winapi._pid(root)).lower() not in browser.BROWSERS or winapi._mouse_on(root)):
            return
        due = time.monotonic() + (0.1 if self._picked(self.prev) or self._kbd_switched() else 0.35)
        self._stray = (root, due, due + 1.0)

    def _check_stray(self, now):
        root, due, end = self._stray
        fg = winapi._u32.GetForegroundWindow()
        if not fg or (winapi._root_owner(fg) or fg) != root:
            if fg or now > end:
                self._stray = None
            return
        if now < due:
            return
        if winapi._mouse_on(root):
            self._stray = None
        elif parking._is_stray(root):
            self._stray = None
            _tell_picked(root)
            self.trace.append((round(now, 3), root, "user picked a window that was almost off-screen"))
            self.on_stray(root)
        elif now > end or not winapi._u32.IsIconic(root):
            self._stray = None

    def _hand_over(self, root, why):
        self.hwnds.discard(root)
        self.user = root
        self._switch_click_t = -9.0
        _tell_picked(root)
        self.trace.append((round(time.monotonic(), 3), root, why))
        if self.on_summon:
            self.on_summon(root)

    def _picked_parked(self, h, prev):
        """Root of the parked window the user just picked in the taskbar or the task switcher, else 0. Holds whatever
        the guard thinks is in front (nothing, or a window the user minimized) and also once it rests: a parked window
        that comes to the front unseen is no use to them."""
        if not h or h == prev or inputs.consent or inputs.user_idle() >= PICK_IDLE:
            return 0
        root = winapi._root_owner(h) or h
        d = self.desk() if callable(self.desk) else self.desk
        if not d or not (root in (getattr(d, "ghosts", None) or ())
                         or (root in self._live_hwnds() and parking._parked_far(root))):
            return 0
        if (time.monotonic() - self._user_min_t < 0.5
                and not (root == self._user_min_h and self._switch_click_t > self._user_min_t)):
            # the user minimized their window and Windows activated the next one by itself. The same one is a pick only
            # with a new click on the taskbar: the one before put it away
            return 0
        if self.user and not (winapi._u32.IsWindow(self.user) and getattr(winapi._u32, "IsWindowVisible", lambda _: 1)(self.user)):
            return 0  # same when they closed it (from its taskbar thumbnail, say)
        if h != root or winapi._class_name(h) == "#32770":
            # its dialog or bubble: Windows activates that one when the user picks the window. Only after a click on
            # the taskbar or from the switcher itself: they also come up by themselves
            return root if (prev and _is_switcher(prev)) or self._clicked_switcher() else 0
        return root if self._picked(prev) or self._kbd_switched() else 0

    def _follow(self, h):
        """Take h for the user's window. A minimized one is not: a session put it away while it had the front, or it is
        on its way up. Look again in a moment."""
        if parking._user_window(h):
            self.user = h
            return True
        if h and getattr(winapi._u32, "IsIconic", lambda _: 0)(h):
            self._retry_t = time.monotonic() + 0.1
        return False

    def _return_lent(self, h):
        """Nobody has a window in view, and a bubble of a driven window took the front. It keeps it while it is open:
        Chromium closes a bubble that loses it. Once it closes, the front goes back to the window that had it, and only
        then: giving it back at any other time made two sessions fight over the front."""
        root = winapi._root_owner(h) or h
        if root not in self._live_hwnds():
            self._outside, self._lent = h, 0
        elif self.user:
            self._lent = 0
        elif h != root:
            if not self._lent:
                self._lent = self._outside or winapi._u32.GetShellWindow()
                self._lent_end = time.monotonic() + LENT_MAX
        elif self._lent:
            self._give_lent(h, root, "bubble closed")

    def _give_lent(self, h, root, why):
        """The front goes back to the window that had it, or to the desktop when that one is gone. A failure is tried
        again by the loop."""
        lent = self._lent
        if not parking._parked_far(root):  # its window came into view: the user has it
            self._lent = 0
            return
        if not winapi._u32.IsWindow(lent) or _is_switcher(lent):
            lent = winapi._u32.GetShellWindow()
        ok = bool(lent) and _give_foreground(lent)
        self._lent = 0 if ok else self._lent
        self._lent_end = self._lent_retry = time.monotonic() + 0.7
        self.trace.append((round(time.monotonic(), 3), h, f"{why}: front " + ("returned" if ok else "NOT returned")))

    def _check_lent(self, now):
        """Loop: a bubble holds the front. Give it back when it has been open too long, or the task ended, whatever
        happened to the events that should have told that it closed."""
        if now < self._lent_retry or (now < self._lent_end and now <= self.until):
            return
        h = winapi._u32.GetForegroundWindow() or 0
        root = (winapi._root_owner(h) or h) if h else 0
        if root and root in self._live_hwnds():
            self._give_lent(h, root, "bubble open too long" if h != root else "bubble closed")
        else:
            self._lent = 0  # the user, or another session, moved the front

    def check(self, h):
        prev, self.prev = self.prev, h
        u = self.user
        if prev and h and h != prev:
            left = winapi._root_owner(prev) or prev
            if (_told_picked(left) and (winapi._root_owner(h) or h) != left and inputs.user_idle() < PICK_IDLE
                    and parking._user_window(h) and not _is_switcher(h)):
                _forget_picked(left)  # the user went on to another window: if that one comes up now, nobody picked it
        root = self._picked_parked(h, prev)
        if root:
            self._notify_visibility(h)
            self._hand_over(root, "user picked a parked window")
            return
        clicked = self._clicked_switcher()
        if h and h != prev and clicked and not _is_switcher(h):
            self._switch_click_t = -9.0  # that click brought this window up: it says nothing about the next one
        if not h or time.monotonic() > self.until:
            if h:
                self._rest(h)
            return
        if h != prev:
            self._notify_visibility(h)
        if h == u or inputs.consent:
            return
        root = winapi._root_owner(h) or h  # GA_ROOTOWNER: a dialog of the user's own window is theirs
        if not u:
            # User just minimized a driven window they were watching: adopt whatever window Windows focused next.
            if root not in self._live_hwnds() and self._follow(h):
                self.trace.append((round(time.monotonic(), 3), h, "user"))
            self._return_lent(h)
            return
        if root == u:
            return
        if not winapi._u32.IsWindow(u) or getattr(winapi._u32, "IsIconic", lambda _: 0)(u):
            # User closed or minimized their foreground window (e.g. minimized a game to watch Brave behind it)
            d = self.desk() if callable(self.desk) else self.desk
            if (root in (getattr(d, "ghosts", None) or ())
                    and root not in (getattr(d, "_occluded_ghosts", None) or ())):
                self.user = 0  # Windows activated a parked window that stays off-screen: not one the user looks at
            else:
                self.hwnds.discard(root)
                if not self._follow(h):
                    self.user = 0
            self._return_lent(h)
            if self.on_reveal:
                try:
                    self.on_reveal(u)
                except Exception:
                    pass
            return
        d = self.desk() if callable(self.desk) else self.desk
        if _told_picked(root):  # another session saw the user pick it: follow them, it did not activate itself
            if root in (getattr(d, "ghosts", None) or ()):
                self._hand_over(root, "user picked a parked window (seen by another session)")
            else:
                self.hwnds.discard(root)
                self.user = root
                self.trace.append((round(time.monotonic(), 3), h, "user (seen by another session)"))
            return
        quiet = inputs.user_idle()
        picked = clicked or (quiet < PICK_IDLE and self._picked(prev))
        idle = quiet >= (PICK_IDLE if clicked else 0.6)
        hwnds = self._live_hwnds()
        # A window winhands drives is never the user's while it works (it sits off-screen or minimized): Chromium
        # activates itself now and then on background input, even under Windows' focus lock. Another window of
        # a driven app (its popup, a newly detached browser window) counts too while idle or mid-run unless it is
        # another pre-existing top-level window the user clicked (e.g. a second Brave window watching a video).
        preexisting_user = not idle and parking._user_window(root) and root in (getattr(d, "before", None) or ())
        same_pid = winapi._pid(root) in {winapi._pid(x) for x in hwnds}
        kbd_sw = (not idle) and self._kbd_switched()
        mine = root in hwnds or (same_pid and not preexisting_user and (idle or (self.until == float("inf") and not picked and not kbd_sw)))
        live_ghosts = (set(getattr(d, "ghosts", ()) or ()) | set(getattr(d, "detached", ()) or ())) if d else set()
        is_dlg = h != root or winapi._class_name(h) == "#32770"
        clicked_exposed = (not idle and not is_dlg and root not in live_ghosts and self._clicked_exposed(root, u))
        post_done = getattr(self, "done_grace", False) or (
            self.until != float("inf") and (self.until - time.monotonic()) <= 2.0 and not getattr(d, "win", None)
        )
        if mine and root in hwnds and not idle and not is_dlg and (
            picked or kbd_sw or clicked_exposed or (post_done and root not in live_ghosts)
        ):
            # the user clicked a parked window's taskbar button, used Alt+Tab / Win+N / Alt+Esc, clicked directly
            # on an exposed driven window beside their front window, or brought up a window after done(): hand over.
            self._hand_over(root, "user picked a parked window")
            return
        if not mine and (not idle or self.until != float("inf")):
            # the user switched windows, or between steps an app of theirs came up by itself (a game that
            # finished loading): follow, never fight
            if prev:
                inputs.fake_active.discard(winapi._u32.GetAncestor(prev, 2) or prev)
            if self._follow(h):
                if self.on_background and d is not None:
                    bg_h = getattr(d, "_win_hwnd", 0) or 0
                    if bg_h and bg_h != root and winapi._class_name(bg_h) == "Chrome_WidgetWin_1":
                        try:
                            self.on_background(bg_h)
                        except Exception:
                            pass
            self.trace.append((round(time.monotonic(), 3), h, "user"))
            return
        # an app winhands drives jumped up, or something came up during a step with nobody at the keyboard
        self._give_back(h)

    def _rest(self, h):
        """Between tasks, with windows still parked: keep knowing which window the user is in, and give it back when a
        parked one takes the foreground (their keys would go to a window they cannot see)."""
        d = self.desk() if callable(self.desk) else self.desk
        ghosts = getattr(d, "ghosts", None) or ()
        if not ghosts or inputs.consent:
            return
        root = winapi._root_owner(h) or h
        if root in ghosts:
            u = self.user
            if u and u not in ghosts and parking._parked_far(root) and winapi._u32.IsWindow(u) and not winapi._u32.IsIconic(u):
                self._give_back(h)
        elif parking._user_window(h) and not _is_switcher(h):
            self.user = h

    def _give_back(self, h):
        u = self.user
        now = time.monotonic()
        if parking._parked_far(u) or getattr(winapi._u32, "IsIconic", lambda _: 0)(u):  # put away meanwhile: they are not looking at it
            self.user = 0
            return
        self.gave = [t for t in self.gave if now - t < 2] + [now]
        if len(self.gave) > 6:
            self.trace.append((round(now, 3), h, "too many"))
            self._retry_t = now + 0.7
            return  # something keeps grabbing it: do not fight now, look again in a moment
        # plain SetForegroundWindow first; Windows' lock refuses it, so earn the right the way Chromium does (F24
        # hotkey, ~1 ms); attaching to the app's thread is the last resort: it waits while that thread is busy
        ok = bool(winapi._u32.SetForegroundWindow(u)) and winapi._u32.GetForegroundWindow() == u
        for i in range(3):
            if ok:
                break
            ok = self._reclaim(u) or (i == 2 and _give_foreground(u))
        if ok and h and h != u and winapi._u32.IsWindow(h) and not getattr(winapi._u32, "IsIconic", lambda _: 0)(h):
            # Also slot the jumped window or its modal file-picker dialog (#32770) behind the user's window
            winapi._slot_behind(h, u, 0, 0, 0, 0, 0x0013)  # NOSIZE|NOMOVE|NOACTIVATE (never promotes to WS_EX_TOPMOST)
        if ok and h:
            inputs.fake_active.discard(winapi._u32.GetAncestor(h, 2) or h)
        if ok:
            self._notify_visibility(u)
        self._retry_t = 0.0 if ok else now + 0.7
        ms = round((time.monotonic() - now) * 1000)
        self.trace.append((round(now, 3), h, f"given back in {ms} ms" if ok else f"give back FAILED ({ms} ms)"))

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        winapi._u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.tid = winapi._mk.GetCurrentThreadId()
        hook = winapi._mu.SetWinEventHook(0x0003, 0x0003, None, self._proc, 0, 0, 0x0000)  # FOREGROUND; OUTOFCONTEXT: our own calls count too
        min_hook = winapi._mu.SetWinEventHook(0x0016, 0x0016, None, self._min_proc, 0, 0, 0x0000)  # EVENT_SYSTEM_MINIMIZESTART
        move_hook = winapi._mu.SetWinEventHook(0x000B, 0x000B, None, self._move_proc, 0, 0, 0x0000)  # EVENT_SYSTEM_MOVESIZEEND
        # a driven window whose bid for the front was refused flashes its taskbar button for seconds: a hidden,
        # never shown window hears the shell's HSHELL_FLASH and stops it at once
        shell_msg = winapi._mu.RegisterWindowMessageW("SHELLHOOK")
        shell_win = winapi._mu.CreateWindowExW(0x80, "Static", None, 0x80000000, 0, 0, 0, 0, None, None, None, None)
        if shell_win:
            winapi._mu.RegisterShellHookWindow(shell_win)
        self.ready.set()
        last, blocking, last_occ_check = 0, False, 0.0
        try:
            while True:
                armed = (bool(self.user) or bool(self._live_hwnds())) and time.monotonic() <= self.until
                if armed and not self.hk_vk:  # only sessions that work take one: there are few
                    for vk in (0x87, 0x86, 0x84, 0x83, 0x82, 0x81, 0x80):  # F24, F23, F21..F17 (skip F22)
                        if winapi._u32.RegisterHotKey(None, 0x5A00 + vk, 0x4000, vk):  # MOD_NOREPEAT, thread hotkey
                            self.hk_vk = vk
                            break
                if armed != blocking:
                    # Chromium (Chrome, Edge, Brave, Electron apps) brings itself to the front past Windows' focus
                    # lock with a hotkey it sends itself (ForegroundHelper: RegisterHotKey F22 + SendInput F22).
                    # Holding F22 while winhands works makes that trick fail: no self-activation over the user's
                    # window. Released when the guard rests, so links the user opens bring their browser up.
                    if armed:
                        blocking = self.block_f22 and bool(winapi._u32.RegisterHotKey(None, 0x5B85, 0, 0x85))
                    else:
                        winapi._u32.UnregisterHotKey(None, 0x5B85)
                        blocking = False
                d0 = self.desk() if callable(self.desk) else self.desk
                parked = bool(getattr(d0, "ghosts", None))  # between tasks: still notice a click on the taskbar
                wait_ms = ((15 if self.until == float("inf") else 50) if armed
                           else 50 if parked or self._stray or self._lent else 0xFFFFFFFF)
                winapi._u32.MsgWaitForMultipleObjects(0, None, False, wait_ms, 0x04FF)  # QS_ALLINPUT
                while winapi._u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE (also runs WinEvents)
                    if msg.message == 0x0012:  # WM_QUIT
                        return
                    if msg.message == 0x0312 and msg.wParam == 0x5B85:  # WM_HOTKEY F22: an app tried to jump up
                        self.trace.append((round(time.monotonic(), 3), 0, "blocked a self-activation (F22)"))
                        continue
                    if shell_win and msg.message == shell_msg and msg.wParam == 0x8006:  # HSHELL_FLASH
                        self._unflash(msg.lParam)
                        continue
                    winapi._u32.TranslateMessage(ctypes.byref(msg))
                    winapi._u32.DispatchMessageW(ctypes.byref(msg))
                if self._stray:
                    try:
                        self._check_stray(time.monotonic())
                    except Exception:
                        self._stray = None
                if self._lent and not self._busy:
                    self._busy = True
                    try:
                        self._check_lent(time.monotonic())
                    except Exception:
                        self._lent_end = self._lent_retry = time.monotonic() + 0.7
                    finally:
                        self._busy = False
                if parked and not armed and getattr(winapi._u32, "GetAsyncKeyState", lambda _: 0)(0x01) & 0x8000:
                    self._note_click(time.monotonic())
                if armed and not self._busy:
                    now = time.monotonic()
                    pt = _W.POINT()
                    if winapi._u32.GetCursorPos(ctypes.byref(pt)):
                        cur = (pt.x, pt.y)
                        if self._last_cursor is not None and cur != self._last_cursor:
                            self._cursor_moved = now
                        self._last_cursor = cur
                    if getattr(winapi._u32, "GetAsyncKeyState", lambda _: 0)(0x01) & 0x8000:
                        self._note_click(now)
                    self._poll_switch_keys(now)
                    fg = winapi._u32.GetForegroundWindow() or 0
                    if fg != last or (self._retry_t and now >= self._retry_t):
                        last, self._retry_t = fg, 0.0
                        self._busy = True
                        try:
                            self.check(fg)
                        except Exception:
                            pass
                        finally:
                            self._busy = False
                    if self.on_reveal and now - last_occ_check >= 0.15:
                        last_occ_check = now
                        d = self.desk() if callable(self.desk) else self.desk
                        if d:
                            glock = getattr(d, "_glock", None)
                            if callable(glock):
                                with glock():
                                    occ_g = tuple(getattr(d, "_occluded_ghosts", ()) or ())
                                    above_map = getattr(d, "_occluded_above", {}) or {}
                                    pairs = [(gh, tuple(above_map.get(gh) or ())) for gh in occ_g]
                            else:
                                occ_g = tuple(getattr(d, "_occluded_ghosts", ()) or ())
                                above_map = getattr(d, "_occluded_above", {}) or {}
                                pairs = [(gh, tuple(above_map.get(gh) or ())) for gh in occ_g]
                            for _gh, above in pairs:
                                if above and any(
                                    not getattr(winapi._u32, "IsWindow", lambda _: 1)(x)
                                    or not getattr(winapi._u32, "IsWindowVisible", lambda _: 1)(x)
                                    or getattr(winapi._u32, "IsIconic", lambda _: 0)(x)
                                    for x in above
                                ):
                                    try:
                                        self.on_reveal(0)
                                    except Exception:
                                        pass
                                    break
        finally:
            if hook:
                winapi._mu.UnhookWinEvent(hook)
            if min_hook:
                winapi._mu.UnhookWinEvent(min_hook)
            if move_hook:
                winapi._mu.UnhookWinEvent(move_hook)
            if self.hk_vk:
                winapi._u32.UnregisterHotKey(None, 0x5A00 + self.hk_vk)
            if blocking:
                winapi._u32.UnregisterHotKey(None, 0x5B85)
            if shell_win:
                winapi._mu.DeregisterShellHookWindow(shell_win)
                winapi._mu.DestroyWindow(shell_win)

    def _unflash(self, h):
        """Stop the taskbar flash of a window winhands drives (a refused self-activation), while the guard works."""
        if not h or time.monotonic() > self.until or (winapi._root_owner(h) or h) not in self._live_hwnds():
            return
        fw = winapi._FLASHWINFO(ctypes.sizeof(winapi._FLASHWINFO), h, 0, 0, 0)  # FLASHW_STOP
        winapi._mu.FlashWindowEx(ctypes.byref(fw))
        self.trace.append((round(time.monotonic(), 3), h, "stopped a taskbar flash"))


def _give_foreground(h):
    """Give the foreground back to the user's window h (they had it before something of ours took it)."""
    if winapi._u32.SetForegroundWindow(h) and winapi._u32.GetForegroundWindow() == h:
        return True
    fg_tid = winapi._u32.GetWindowThreadProcessId(winapi._u32.GetForegroundWindow(), None)
    me = inputs._k32.GetCurrentThreadId()
    if fg_tid and fg_tid != me and winapi._u32.AttachThreadInput(me, fg_tid, True):
        try:  # sharing the current foreground thread's input state lets us hand the foreground on
            winapi._u32.SetForegroundWindow(h)
        finally:
            winapi._u32.AttachThreadInput(me, fg_tid, False)
    return winapi._u32.GetForegroundWindow() == h

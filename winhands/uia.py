"""UI Automation: Codex-style window trees, live (the tree as data is in tree.py).

One BuildUpdatedCache call fetches the whole window subtree (TreeScope=Subtree, filtered to
the control view and on-screen elements); pure functions prune, collapse and render it.
Element ids are bound to the latest snapshot of their window: acting on an id re-reads the
live element and fails closed (StaleTarget) if it vanished or changed.
"""
import ctypes, ctypes.wintypes, functools, json, logging, os, re, shutil, subprocess, threading, time
try:
    import winreg
except ImportError:
    winreg = None

from . import browser, clipboard, common, focus, inputs, locking, parking, watchdog, winapi
from .tree import (CONTAINERS, INTERACTIVE, Registry, UIA_VALUE_CAP, _BTN, _active_nodes, _bare_url, _clip, _fold,
                  _needs_wake, _prune_list, _squash, _top_docs, all_nodes, canvas_like, cap_lines, collapse_lists,
                  completed, diff, field_holds, flatten, is_address_bar, is_chat, is_exact, is_gone, is_loose,
                  loose_hits, node_line, reformatted, render, risky, role_name, route_line, same_element,
                  shows_part_of, similar_nodes, stale_reason, trim_browser_chrome)

logging.getLogger("comtypes").setLevel(logging.WARNING)

SHOW_LINES = int(os.environ.get("WINHANDS_SHOW_LINES", "180"))
FIND_LINES = 100  # lines find() prints


class Desk:
    def __init__(self, deny=()):
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient
        self.auto, self.deny = auto, [d.lower() for d in deny]
        self.reg = Registry()
        self.last = {}          # hwnd -> {id: line} at last observe (diff baseline)
        self.flat = {}          # hwnd -> nodes of the latest snapshot (find() cache)
        self.canvas = {}        # hwnd -> canvas-like at the latest observe (after_action skips its diff)
        self.ghosts = parking.GhostBook()  # hwnd -> original _WP (WINDOWPLACEMENT) for minimized windows kept active off-screen
        self.locks = locking.WindowLocks() # cross-process per-hwnd execution mutex + soft session lease
        self.win = None         # current target window (uiautomation Control)
        self.before = set()     # top-level windows before the current action
        self.hidden = set()     # our own overlay windows
        self.confirmed = False  # guardian: risky actions allowed for this run
        self.acted = False      # whether this run performed any UI action
        self.done_flag = False  # release ghosts after after_action() when done() was called
        self.detached = {}      # hwnd of a tab click() moved to its own window -> {"orig": browser hwnd, "tab": name}
        self.parked = {}        # dialog hwnd -> (parked owner, x, y on screen where Windows had put it)
        self._park_lock = threading.Lock()
        self._ghost_lock = threading.RLock()
        self.faded = set()       # windows made transparent at creation, until they are parked
        self._internal_min = {}  # hwnd -> monotonic deadline: minimizes done by winhands itself (ignored by on_minimize)
        self._occluded_ghosts = set()  # non-minimized Chromium windows temporarily occlusion-shielded at 1px edge
        self._occluded_rects = {}      # hwnd -> original on-screen (l, t, r, b) before occlusion-shielding
        self._occluded_above = {}      # hwnd -> set of hwnds that were strictly above it when shielded
        self._awake_bg = set()         # non-minimized covered Chromium windows kept awake in-place by OcclusionKeeper
        self._dialog_owners = {}       # modal dialog hwnd -> owner hwnd (restored when dialog closes)
        self._driven_hwnds = set()     # plain ints of background windows targeted during this task (hook-thread safe)
        self.parker = parking.DialogParker(self._park_dialog, self._fade_new, self._popup_moved)
        self.occlusion = parking.OcclusionKeeper()
        self.on_first_ghost = None     # lazy callback invoked once on the first real ghost park (e.g. start watchdog)
        self._first_ghost_fired = False
        self.last_ghost_use = 0.0
        self.stop = lambda: None
        self.ct = dict(auto.ControlTypeNames)
        ia = _AutomationClient.instance().IUIAutomation
        cr, cr_g = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        cr_s, cr_gs = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        for pid in (common.P_RID, common.P_RECT, common.P_TYPE, common.P_NAME, common.P_FOCUS, common.P_ENABLED, common.P_INVOKE,
                    common.P_EXPAND_OK, common.P_SCROLL_OK, common.P_SEL_OK, common.P_TOGGLE_OK, common.P_VALUE_OK, common.P_LEGACY_OK, common.P_VALUE,
                    common.P_READONLY, common.P_EXPAND, common.P_SELECTED, common.P_TOGGLE):
            cr.AddProperty(pid)
            cr_g.AddProperty(pid)
            cr_s.AddProperty(pid)
            cr_gs.AddProperty(pid)
        cr.TreeScope = cr_g.TreeScope = 7      # element + children + descendants, in one cross-process call
        cr_s.TreeScope = cr_gs.TreeScope = 3   # element + direct children (resilient fallback on COMError)
        vis_cond = ia.CreateAndCondition(ia.ControlViewCondition, ia.CreatePropertyCondition(30022, False))
        cr.TreeFilter = cr_s.TreeFilter = vis_cond
        cr_g.TreeFilter = cr_gs.TreeFilter = ia.ControlViewCondition
        self.cr, self.cr_ghost = cr, cr_g
        self.cr_step, self.cr_ghost_step = cr_s, cr_gs

    def _mark_internal_min(self, h, secs=0.4):
        m = getattr(self, "_internal_min", None)
        if m is not None and h:
            m[h] = time.monotonic() + secs

    def _is_internal_min(self, h):
        m = getattr(self, "_internal_min", None)
        if not m or h not in m:
            return False
        if time.monotonic() <= m[h]:
            return True
        m.pop(h, None)
        return False

    @property
    def win(self):
        return self.__dict__.get("_win")

    @win.setter
    def win(self, val):
        self.__dict__["_win"] = val
        h = 0
        if val is not None:
            try:
                h = int(val.NativeWindowHandle)
            except Exception:
                h = 0
        self.__dict__["_win_hwnd"] = h
        if h:
            try:
                fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                fg_root = (winapi._root_owner(fg) or fg) if fg else 0
                if fg_root and h != fg_root:
                    self.__dict__.setdefault("_driven_hwnds", set()).add(h)
                owner = winapi._root_owner(h)
                if owner and owner != h and getattr(winapi._u32, "IsWindow", lambda _: 0)(owner):
                    self.__dict__.setdefault("_dialog_owners", {})[h] = owner
            except Exception:
                pass

    @property
    def acted(self):
        return bool(self.__dict__.get("_acted", False))

    @acted.setter
    def acted(self, val):
        self.__dict__["_acted"] = bool(val)
        self.__dict__["_fresh_obs"] = None
        if val:
            self.__dict__["_reading"] = False
            self.__dict__["_acted_before"] = self.__dict__.get("_acted_at")
            self.__dict__["_acted_at"] = time.perf_counter()

    def _glock(self):
        lock = self.__dict__.get("_ghost_lock")
        if lock is None:
            lock = self._ghost_lock = threading.RLock()
        return lock

    def lock_window(self, h, timeout=None, show=True):
        """Acquire cross-process execution lock for hwnd when WindowLocks is configured on this Desk. Every action
        comes through here with the window it is about to use: on_target tells the overlay (show=False: not this time)."""
        locks = self.__dict__.get("locks")
        if locks is None or not h:
            return None
        got = locks.acquire(h, stop=getattr(self, "stop", None), timeout=timeout)
        cb = self.__dict__.get("on_target")
        if cb and show:
            cb(h)
        return got

    def unlock_windows(self, clear_claims=False):
        """Release all execution mutexes held by this Desk; clear_claims=True drops soft leases on done()/idle."""
        locks = self.__dict__.get("locks")
        if locks is not None:
            locks.release_run(clear_claims=clear_claims)

    def _other_session(self, h):
        locks = self.__dict__.get("locks")
        return locks.other_active(h) if (locks is not None and h) else None

    # --- ghost mode (minimized windows & occluded Chromium windows kept active in background) ---
    def has_bg_state(self):
        """True while any window is parked in Ghost Mode, kept awake in-place, or OcclusionKeeper is active."""
        occ = self.__dict__.get("occlusion")
        return bool(self.ghosts or self.__dict__.get("_awake_bg") or (occ is not None and occ.active))

    def keep_awake(self, h):
        """Keep a non-minimized background Chromium browser live: if 100% covered, park off-screen via
        ensure_ghost() (auto-restored when uncovered); if exposed on a side monitor, keep awake in place."""
        h = winapi._popup_owner(h) or h
        if not h or not winapi._u32.IsWindow(h) or winapi._u32.IsIconic(h):
            return False
        if not (inputs.virtual and not inputs.consent
                and winapi._class_name(h) == "Chrome_WidgetWin_1"
                and winapi._exe(winapi._pid(h)).lower() in browser.BROWSERS
                and h != getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()):
            return False
        if winapi._is_occluded(h, ghost=False):
            return self.ensure_ghost(h)
        occ = self.__dict__.get("occlusion")
        if occ is None:
            return False
        with self._glock():
            if h in self.ghosts:
                occ.poke()
                self.last_ghost_use = time.monotonic()
                return True
            if not occ.acquire(pulse=True, follow_ms=80):
                return False
            self.__dict__.setdefault("_awake_bg", set()).add(h)
            self.last_ghost_use = time.monotonic()
            if getattr(self, "parker", None):
                self.parker.start()
        return True

    @staticmethod
    def _offscreen_slot(h, w):
        """Pick a non-overlapping off-screen X slot <= -16000 so concurrent sessions never stack ghosts."""
        occupied = []
        try:
            r = ctypes.wintypes.RECT()
            for x in winapi._top_hwnds():
                if x == h:
                    continue
                if getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(x, ctypes.byref(r)) and r.left <= -10000:
                    occupied.append((r.left, r.right))
        except Exception:
            pass
        span = max(800, w)
        for gx in (-16000, -18400, -20800, -23200, -25600):
            if not any(gx < ox1 and gx + span > ox0 for ox0, ox1 in occupied):
                return gx
        return -16000

    def ensure_ghost(self, h):
        """Keep minimized (IsIconic) windows and 100%-covered Chromium browsers active off-screen with
        OcclusionKeeper:
        - Covered (non-minimized) Chromium parks atomically off-screen at its own non-overlapping slot
          (-16000 - k*2400, 0) via SetWindowPos (zero SW_SHOWNOACTIVATE flash, zero covering window, live
          PrintWindow at 145 FPS) and snaps back to its exact original coordinates the instant the covering
          window is moved, minimized, or closed (reveal_unoccluded).
        - Minimized Chromium parks off-screen at (-16000 - k*2400, 0) preserving work-area/rcNorm size.
        - Falls back to 1px uncovered edge-slot parking only when OcclusionKeeper is unavailable."""
        if not h or not winapi._u32.IsWindow(h):
            return False
        main = winapi._popup_owner(h)
        if main:
            return self.ensure_ghost(main)
        fire_first = None
        with self._glock():
            occ = self.__dict__.get("occlusion")
            if h in self.ghosts and not winapi._u32.IsIconic(h):
                self.last_ghost_use = time.monotonic()
                if occ is not None and occ.active:
                    occ.poke()
                self._park_popups(h)
                return True
            iconic = bool(winapi._u32.IsIconic(h))
            if not iconic and parking._parked_far(h) and (h in (self.__dict__.get("parked") or ())
                                                  or winapi._root_owner(h) not in (0, h)):
                return False  # a dialog moved off-screen along with its owner (GA_ROOTOWNER): it goes back with it
            if not iconic and parking._parked_far(h):
                # Another session parked it: share it, keeping its real position (that session may leave first)
                wp0 = parking._journal_placement(h)
                if wp0 is None:
                    wp0 = winapi._WP(ctypes.sizeof(winapi._WP))
                    winapi._u32.GetWindowPlacement(h, ctypes.byref(wp0))
                    wp0.showCmd = 2
                if occ is not None:
                    occ.acquire(pulse=False)
                if getattr(self, "parker", None):
                    self.parker.start()
                self.ghosts[h] = parking._sane_placement(wp0)
                self.last_ghost_use = time.monotonic()
                self._park_popups(h)
                return True
            occluded_browser = False
            if not iconic:
                if (inputs.virtual and not inputs.consent
                        and winapi._class_name(h) == "Chrome_WidgetWin_1"
                        and winapi._exe(winapi._pid(h)).lower() in browser.BROWSERS
                        and h != getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                        and winapi._is_occluded(h, ghost=False)):
                    occluded_browser = True
                else:
                    return False
            else:
                self.__dict__.get("_awake_bg", set()).discard(h)
                shared = self.ghosts.get(h)
                if isinstance(shared, winapi._WP) and h not in self.__dict__.get("_occluded_ghosts", ()):
                    shared.showCmd = 2  # the user minimized it since: that is how it goes back
                    self.ghosts[h] = shared  # also in the journal
            self.last_ghost_use = time.monotonic()
            occ_above = None
            if occluded_browser:
                try:
                    ths = winapi._top_hwnds()
                    if h in ths:
                        occ_above = set(ths[:ths.index(h)])
                except Exception:
                    pass
            is_chrome = winapi._class_name(h).startswith("Chrome_WidgetWin_")
            wp0 = self.ghosts.get(h)
            zoomed0 = bool(getattr(winapi._u32, "IsZoomed", lambda _: 0)(h)) if occluded_browser else False
            if not isinstance(wp0, winapi._WP):
                wp0 = winapi._WP(ctypes.sizeof(winapi._WP))
                winapi._u32.GetWindowPlacement(h, ctypes.byref(wp0))
                if occluded_browser:
                    wp0.showCmd = 3 if zoomed0 else 1
                    if zoomed0:
                        wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
                parking._sane_placement(wp0)
            r0 = ctypes.wintypes.RECT()
            have_r0 = occluded_browser and bool(getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)))
            z_after = 1
            used_occ = False
            if is_chrome:
                _, _, vh = winapi._virtual_edge()
                vx0, vy0, vx1, vy1 = winapi._virtual_bounds()
                work = None
                if occluded_browser and have_r0:
                    w = max(800, min(r0.right - r0.left, max(1920, vx1 - vx0)))
                    h_px = max(600, r0.bottom - r0.top)
                else:
                    if wp0.flags & 2:
                        mon_from = getattr(winapi._u32, "MonitorFromRect", None)
                        try:
                            work = winapi._work_area(mon_from and mon_from(ctypes.byref(wp0.rcNorm), 2))
                        except Exception:
                            work = None
                    if work and work[2] - work[0] >= 800 and work[3] - work[1] >= 600:
                        w, h_px = work[2] - work[0], work[3] - work[1]
                    else:
                        w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
                        h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top, vh - 40)
                if occ is not None and occ.acquire(pulse=False):
                    gx, gy, z_after, uncovered, used_occ = self._offscreen_slot(h, w), 0, 1, True, True
                    if not occluded_browser and not (work and work[2] - work[0] >= 800 and work[3] - work[1] >= 600):
                        nw, nh = wp0.rcNorm.right - wp0.rcNorm.left, wp0.rcNorm.bottom - wp0.rcNorm.top
                        if nw >= 800 and nh >= 600:
                            w, h_px = nw, nh
                else:
                    gx, gy, z_after, uncovered = parking._pick_ghost_slot(w, h_px, h=h)
                    if occluded_browser and not uncovered:
                        return False  # every monitor edge is covered: leave in place for _pulse_wake
            else:
                w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
                gx, gy = self._offscreen_slot(h, w), 0
                h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top)
            if getattr(self, "parker", None):
                self.parker.start()  # before the owner shows/acts: its dialogs fade & park off-screen
            if h not in self.ghosts:
                self.ghosts[h] = wp0
            if occluded_browser:
                self.__dict__.get("_awake_bg", set()).discard(h)
                self.__dict__.setdefault("_occluded_ghosts", set()).add(h)
                if have_r0:
                    self.__dict__.setdefault("_occluded_rects", {})[h] = (r0.left, r0.top, r0.right, r0.bottom)
                if occ_above is not None:
                    self.__dict__.setdefault("_occluded_above", {})[h] = occ_above
            try:
                winapi._dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)   # DWMWA_TRANSITIONS_FORCEDISABLED
            except Exception:
                pass
            if occluded_browser:
                if used_occ:
                    # Atomic off-screen move behind HWND_BOTTOM (no SW_SHOWNOACTIVATE flash over covering window)
                    if zoomed0:
                        style = getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                        getattr(winapi._u32, "SetWindowLongW", lambda *a: 0)(h, -16, style & ~0x01000000)
                    winapi._u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010 | (0x0020 if zoomed0 else 0))
                    inputs.fake_active.discard(h)
                    occ.acquire(pulse=True, follow_ms=100)
                    time.sleep(0.08)
                else:
                    wp = winapi._WP(ctypes.sizeof(winapi._WP), 0, 4, wp0.ptMin, wp0.ptMax, ctypes.wintypes.RECT(gx, gy, gx + w, gy + h_px))
                    winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))                          # SW_SHOWNOACTIVATE to uncovered edge
                    if z_after == 1:
                        winapi._u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010)                  # HWND_BOTTOM | SWP_NOACTIVATE
                    else:
                        winapi._slot_behind(h, z_after, gx, gy, w, h_px, 0x0010)                 # behind fg (above full-screen host)
                    inputs.fake_active.discard(h)
                    time.sleep(0.08)  # let Chromium's NativeWindowOcclusionTrackerWin flip OCCLUDED -> VISIBLE
            else:
                wp = winapi._WP(ctypes.sizeof(winapi._WP), 0, 7, wp0.ptMin, wp0.ptMax, ctypes.wintypes.RECT(gx, gy, gx + w, gy + h_px))
                winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))                          # update rcNorm while SW_SHOWMINNOACTIVE
                winapi._u32.ShowWindow(h, 4)                                                 # SW_SHOWNOACTIVATE to (gx, gy)
                if z_after == 1:
                    winapi._u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010)
                else:
                    winapi._slot_behind(h, z_after, gx, gy, w, h_px, 0x0010)
                inputs.fake_active.discard(h)
                if used_occ:
                    time.sleep(0.05)  # let Chromium re-register WinEvent hooks if all browser windows were iconic
                    occ.acquire(pulse=True, follow_ms=100)
                    time.sleep(0.06)
                else:
                    time.sleep(0.03)
            self._park_popups(h)
            cb = self.__dict__.get("on_first_ghost")
            if cb and not self.__dict__.get("_first_ghost_fired"):
                self._first_ghost_fired = True
                fire_first = cb
        if fire_first:
            try:
                fire_first()
            except Exception:
                pass
        return True

    def unghost(self, h, minimize=True, activate=None):
        """Restore a ghost window to its exact original WINDOWPLACEMENT.
        - Originally-minimized ghosts: re-minimized when minimize=True, restored on screen when minimize=False.
        - Occlusion-shielded (originally visible) browsers: put back to their original maximized/normal
          placement behind the foreground window when minimize=True or activate=False (zero focus steal,
          never unexpectedly minimized); activated on screen when minimize=False and activate is not False."""
        with self._glock():
            if self._put_back(h, minimize, activate) == "shared":
                self._leave_popups(h)
                return
            self._unpark(h)  # after its window: while that one is off-screen the watchdog sends its bubbles away again

    def _put_back(self, h, minimize, activate):
        with self._glock():
            self.__dict__.get("_awake_bg", set()).discard(h)
            wp0 = self.ghosts.pop(h, None)
            # parked by another session that found it open behind other windows: this one, the last to leave, puts it
            # back there. It was minimized instead, and the user found their window gone.
            shared_open = minimize and isinstance(wp0, winapi._WP) and wp0.showCmd in (1, 3)
            was_occ = h in self.__dict__.get("_occluded_ghosts", ()) or shared_open
            if was_occ:
                self.__dict__.get("_occluded_ghosts", set()).discard(h)
            orig_rect = self.__dict__.get("_occluded_rects", {}).pop(h, None)
            self.__dict__.get("_occluded_above", {}).pop(h, None)
            inputs.fake_active.discard(h)
            if not self.ghosts and not self.__dict__.get("_awake_bg"):
                if getattr(self, "parker", None):
                    self.parker.stop()
                occ = self.__dict__.get("occlusion")
                if occ is not None and occ.active:
                    occ.release()
            if wp0 is None or not winapi._u32.IsWindow(h):
                return
            if not isinstance(wp0, winapi._WP):
                return
            if minimize and self._other_session(h):
                return "shared"  # another live winhands session is actively using this window: do not restore/minimize under it
            if minimize and getattr(winapi._u32, "GetForegroundWindow", lambda: 0)() == h and self._seen(h):
                return  # the user brought it back (through another session's guard) and is looking at it
            wp = winapi._WP(ctypes.sizeof(winapi._WP), wp0.flags, wp0.showCmd, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
            if was_occ:
                was_zoomed = bool((wp0.flags & 2) or wp0.showCmd == 3)
                if was_zoomed and not orig_rect:  # another session parked it: only that one saw its rect
                    orig_rect = winapi._zoomed_rect(wp0.rcNorm)
                fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                # minimize=True (done()/release_ghosts()) MUST ALWAYS slot behind the user's window, even if h
                # momentarily stole focus; only reveal_unoccluded(minimize=False, activate=False) respects fg==h.
                if minimize or (activate is False and fg != h):
                    after = fg if (fg and fg != h) else 1
                    if orig_rect:
                        ox0, oy0, ox1, oy1 = orig_rect
                        rx = ctypes.wintypes.RECT()
                        fg_overlaps = (bool(fg and fg != h)
                                       and getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(fg, ctypes.byref(rx))
                                       and rx.left < ox1 and rx.right > ox0 and rx.top < oy1 and rx.bottom > oy0)
                        if not fg_overlaps:
                            try:
                                h_top = bool(getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(h, -20) & 0x0008)
                                for x in reversed(winapi._top_hwnds()):
                                    if x == h:
                                        continue
                                    ex_x = getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(x, -20)
                                    if (getattr(winapi._u32, "IsIconic", lambda _: 0)(x) or winapi._class_name(x) in winapi.SHELL_CLASSES
                                            or (ex_x & 0x80000) or ((ex_x & 0x0008) and not h_top)):
                                        continue
                                    if (getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(x, ctypes.byref(rx))
                                            and rx.left < ox1 and rx.right > ox0 and rx.top < oy1 and rx.bottom > oy0):
                                        after = x
                                        break
                            except Exception:
                                pass
                    winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013)  # place behind `after` BEFORE moving back on-screen
                    wp.showCmd = 4  # SW_SHOWNOACTIVATE
                    winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))
                    if was_zoomed:
                        style = getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                        getattr(winapi._u32, "SetWindowLongW", lambda *a: 0)(h, -16, style | 0x01000000)  # WS_MAXIMIZE
                        if orig_rect:
                            winapi._slot_behind(h, after, orig_rect[0], orig_rect[1],
                                         orig_rect[2] - orig_rect[0], orig_rect[3] - orig_rect[1], 0x0010 | 0x0020)
                        else:
                            winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013 | 0x0020)
                    else:
                        winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013)
                    if fg and fg != h and getattr(winapi._u32, "GetForegroundWindow", lambda: 0)() == h and parking._user_window(fg):
                        focus._give_foreground(fg)
                else:
                    # Active summon OR Windows already gave foreground focus to `h`: restore cleanly without slotting behind.
                    wp.showCmd = 3 if was_zoomed else 9  # SW_SHOWMAXIMIZED else SW_RESTORE
                    winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))
            else:
                if minimize:
                    self._mark_internal_min(h)
                    winapi._u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE first
                    wp.showCmd = 7         # SW_SHOWMINNOACTIVE: preserves WPF_RESTORETOMAXIMIZED in wp.flags and never steals focus
                else:
                    wp.showCmd = 3 if (wp0.flags & 2) else 9  # SW_SHOWMAXIMIZED if WPF_RESTORETOMAXIMIZED else SW_RESTORE
                winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))
            try:
                winapi._dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)
                winapi._dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)
            except Exception:
                pass

    @staticmethod
    def _seen(h):
        """True when window `h` is on the user's screen."""
        r = ctypes.wintypes.RECT()
        if not getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r)) or winapi._u32.IsIconic(h):
            return False
        return not winapi._is_parked_rect(r, h) and winapi._on_screen((r.left, r.top, r.right, r.bottom))

    def show_on_screen(self, h):
        """The user picked `h`: make sure it really is on their screen and in front, whoever parked it."""
        seen = False
        for wait in (0.0, 0.12, 0.25):  # a minimize or Chromium's own resize may still be on its way
            time.sleep(wait)
            if not winapi._u32.IsWindow(h) or (seen and winapi._u32.IsIconic(h)):
                return False  # closed, or the user already minimized it again
            if self._seen(h):
                seen = True
                continue
            wp = parking._journal_placement(h)
            if wp is None:
                wp = winapi._WP(ctypes.sizeof(winapi._WP))
                winapi._u32.GetWindowPlacement(h, ctypes.byref(wp))
            parking._sane_placement(wp)
            wp.showCmd = 3 if (wp.flags & 2 or wp.showCmd == 3) else 9  # SW_SHOWMAXIMIZED else SW_RESTORE
            winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))
        if winapi._u32.GetForegroundWindow() != h and inputs.user_idle() < 3:
            focus._give_foreground(h)
        return self._seen(h)

    def picked_slivers(self):
        """Parked windows that show only a sliver at the corner of a monitor: Windows and Chromium move them there when
        they restore them. -> the one in front, when the user opened it and wants to see it. The others go off-screen
        again. One that activated itself is left to the guard, which gives the front back."""
        picked = []
        with self._glock():
            fg = winapi._u32.GetForegroundWindow()
            if not fg:
                return picked  # the front is changing hands, maybe to one of these: look the next time
            front = winapi._root_owner(fg) or fg
            for h in list(self.ghosts):
                if not parking._is_stray(h):
                    continue
                if h == front:
                    if inputs.user_idle() < 3 or focus._told_picked(h):  # (it is looked at every 2 s)
                        picked.append(h)
                    continue
                r = ctypes.wintypes.RECT()
                winapi._u32.GetWindowRect(h, ctypes.byref(r))
                winapi._u32.SetWindowPos(h, 1, self._offscreen_slot(h, r.right - r.left), 0, 0, 0, 0x0011)  # NOSIZE|NOACTIVATE
        return picked

    def reveal_unoccluded(self, _hwnd=0):
        """Called when the user minimizes/moves/closes their covering front window: restore any occlusion-shielded
        browser whose original screen rect is no longer 100% covered by the windows that were originally above it."""
        with self._glock():
            above_map = self.__dict__.get("_occluded_above", {})
            for gh in list(self.__dict__.get("_occluded_ghosts", ())):
                orig = self.__dict__.get("_occluded_rects", {}).get(gh)
                above = above_map.get(gh)
                if orig:
                    wp0 = getattr(self, "ghosts", {}).get(gh)
                    zoomed = isinstance(wp0, winapi._WP) and bool(wp0.flags & 2 or wp0.showCmd == 3)
                    orig = winapi._chromium_box(orig, zoomed)
                if not orig:
                    covered = False
                elif above is not None:
                    try:
                        covered = winapi._rect_covered(orig, only=above)
                    except TypeError:
                        covered = winapi._rect_covered(orig, target_hwnd=gh)
                else:
                    covered = winapi._rect_covered(orig, target_hwnd=gh)
                if not covered:
                    self.unghost(gh, minimize=False, activate=False)
                elif above is not None:
                    # Prune closed/hidden/minimized windows so FocusGuard._loop never spin-fires on_reveal(0)
                    above_map[gh] = {
                        x for x in above
                        if getattr(winapi._u32, "IsWindow", lambda _: 1)(x)
                        and getattr(winapi._u32, "IsWindowVisible", lambda _: 1)(x)
                        and not getattr(winapi._u32, "IsIconic", lambda _: 0)(x)
                    }

    def _fade_new(self, h):
        """A window was just created: if a parked or background-driven window owns it (a dialog on its way: Guardar
        como, a message box), make it fully transparent until it is parked off-screen, so the user never sees a frame."""
        owner = winapi._root_owner(h)
        in_ghost = owner in self.ghosts
        in_bg = owner in self.__dict__.get("_awake_bg", ())
        if not owner or owner == h or not (in_ghost or in_bg):
            return
        if in_bg and not in_ghost and owner == getattr(winapi._u32, "GetForegroundWindow", lambda: 0)():
            return
        if winapi._u32.GetAncestor(h, 1) != winapi._u32.GetDesktopWindow():  # GA_PARENT: top-level windows only
            return
        if in_ghost and winapi._popup_owner(h):
            self._park(h)  # created where it will show, some 10 ms before: moved now, the user sees no frame of it
            return
        if winapi._class_name(h) != "#32770":
            return  # Win32 dialogs only: restyling an app's own popup (Chromium's autofill list) activates the app
        if winapi._fade(h):
            with self._park_lock:
                self.faded.add(h)

    def _unfade(self, h):
        faded = getattr(self, "faded", None)
        if not faded or h not in faded:
            return
        with self._park_lock:
            faded.discard(h)
        winapi._unfade_window(h)

    def _park_dialog(self, h):
        """A window just showed: if it is a dialog of a parked/background window, move it off-screen.
        Either way a window faded at creation is made visible again (off-screen if parked)."""
        try:
            self._park(h)
        finally:
            self._unfade(h)

    def _park(self, h):
        owner = winapi._root_owner(h)  # GA_ROOTOWNER: a confirm box owned by a file dialog counts too
        in_ghost = owner in self.ghosts
        in_bg = owner in self.__dict__.get("_awake_bg", ())
        if not owner or owner == h or not (in_ghost or in_bg):
            return
        if in_bg and not in_ghost and owner == getattr(winapi._u32, "GetForegroundWindow", lambda: 0)():
            return  # user brought the browser to the front: let its dialog show on screen
        if winapi._class_name(h) != "#32770" and winapi._u32.IsWindowEnabled(owner):
            if winapi._popup_owner(h):
                self._park_popup(h, owner, in_ghost)
            return  # tool windows of other apps stay: only Win32 dialogs and windows that block their owner
        r, o = ctypes.wintypes.RECT(), ctypes.wintypes.RECT()
        if not winapi._u32.GetWindowRect(h, ctypes.byref(r)) or winapi._is_parked_rect(r, h):
            return
        if not winapi._u32.GetWindowRect(owner, ctypes.byref(o)):
            return
        with self._park_lock:
            self.parked.setdefault(h, (owner, r.left, r.top))
        if in_bg and not in_ghost:
            tx, ty = -15940, 60  # owner is on-screen behind user's foreground window: park dialog completely off-screen
        else:
            if o.left >= winapi._virtual_edge()[0] - 2:
                try:
                    winapi._dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
            tx, ty = o.left + 60, o.top + 60
        winapi._u32.SetWindowPos(h, 0, tx, ty, 0, 0, 0x0015)  # SWP_NOSIZE|NOZORDER|NOACTIVATE

    def _park_popup(self, h, owner, in_ghost):
        """A bubble, menu or tooltip of a browser winhands works on. Chromium shows them on a visible monitor even when
        their window is off-screen: move it over its window. A browser that is on screen, behind the user's window,
        keeps them, behind the user's window too."""
        r, o = ctypes.wintypes.RECT(), ctypes.wintypes.RECT()
        if not winapi._u32.GetWindowRect(h, ctypes.byref(r)) or r.right <= r.left:
            return
        if not in_ghost:
            fg = winapi._u32.GetForegroundWindow()
            if (fg and (winapi._root_owner(fg) or fg) != owner and parking._user_window(fg)
                    and winapi._u32.GetWindowRect(fg, ctypes.byref(o))
                    and r.left < o.right and r.right > o.left and r.top < o.bottom and r.bottom > o.top):
                winapi._slot_behind(h, fg, 0, 0, 0, 0, 0x4013)  # ASYNCWINDOWPOS|NOSIZE|NOMOVE|NOACTIVATE
            return
        if winapi._is_parked_rect(r, h) or not winapi._u32.GetWindowRect(owner, ctypes.byref(o)) or not winapi._is_parked_rect(o, owner):
            return
        now = time.monotonic()
        with self._park_lock:
            moves = self.__dict__.setdefault("_popup_moves", {})
            if len(moves) > 40:
                for x in [x for x in moves if not winapi._u32.IsWindow(x)]:
                    moves.pop(x, None)
                    self.parked.pop(x, None)
            t0, count = moves.get(h, (now, 0))
            t0, count = (t0, count + 1) if now - t0 < 2 else (now, 1)
            moves[h] = (t0, count)
            if count > 12:
                return  # the app insists: do not fight it forever
            self.parked[h] = (owner, r.left, r.top)
        ax, ay, _, _ = winapi._screen_area((r.left, r.top, r.right, r.bottom))
        # same place inside its window as it had on the monitor, so a menu and its submenu do not overlap
        dx = min(max(r.left - ax, 0), max(0, (o.right - o.left) - (r.right - r.left)))
        dy = min(max(r.top - ay, 0), max(0, (o.bottom - o.top) - (r.bottom - r.top)))
        # NOSENDCHANGING|NOSIZE|NOZORDER|NOACTIVATE. Without NOSENDCHANGING (or with ASYNCWINDOWPOS) the move waits for
        # the browser's thread, busy painting that very menu: the user saw it for up to 76 ms
        winapi._u32.SetWindowPos(h, 0, o.left + dx, o.top + dy, 0, 0, 0x0415)
        if owner not in self.ghosts:
            self._unpark(owner)  # the user picked its window meanwhile

    def _popup_moved(self, h):
        """A window of a watched browser moved (hook thread; the browser reports many of these: quick way out)."""
        if self.ghosts and winapi._popup_owner(h) in self.ghosts:
            self._park(h)

    def _park_popups(self, owner):
        """Popups that were already showing when `owner` was parked (the hook only hears the new ones)."""
        parker = getattr(self, "parker", None)
        if not parker or not hasattr(parker, "watch"):
            return
        try:
            parker.watch(winapi._pid(owner))
            for x in winapi._owned(owner):
                if winapi._u32.IsWindowVisible(x) and winapi._popup_owner(x):
                    self._park(x)
        except Exception:
            pass  # best effort: the page can be worked on anyway

    def _is_ghost(self, h):
        """Parked window, or a popup of one (it is off-screen with it)."""
        return h in self.ghosts or winapi._popup_owner(h) in self.ghosts

    def _leave_popups(self, owner):
        """`owner` stays parked for another session: that one puts back the popups this one moved."""
        if not getattr(self, "parked", None):
            return
        with self._park_lock:
            mine = [(d, x, y) for d, (o, x, y) in self.parked.items() if o == owner]
            for d, x, y in mine:
                self.parked.pop(d, None)
        for d, x, y in mine:
            if winapi._u32.IsWindow(d) and not winapi._mu.GetPropW(d, watchdog.FROM):
                winapi._mu.SetPropW(d, watchdog.FROM, watchdog.pack(x, y))

    def _unpark(self, owner):
        """Put the dialogs of `owner` back where Windows had placed them (the owner leaves the parking)."""
        moved = winapi._moved_popups(owner)  # popups the watchdog moved before this process heard of them
        if not getattr(self, "parked", None) and not moved:
            return
        with self._park_lock:
            mine = [(d, x, y) for d, (o, x, y) in self.parked.items() if o == owner or not winapi._u32.IsWindow(d)]
            for d, _, _ in mine:
                self.parked.pop(d, None)
                moved.pop(d, None)
        mine += [(d, x, y) for d, (x, y) in moved.items()]
        for d, x, y in mine:
            if winapi._u32.IsWindow(d):
                try:
                    winapi._dwm.DwmSetWindowAttribute(d, 13, ctypes.byref(ctypes.c_int(0)), 4)
                except Exception:
                    pass
                winapi._u32.SetWindowPos(d, 0, x, y, 0, 0, 0x0015)

    def check_ghosts(self):
        """Prune closed windows from ghosts, Registry, and per-window caches."""
        with self._glock():
            awake = self.__dict__.get("_awake_bg")
            had_bg = bool(self.ghosts or awake)
            for h in list(self.ghosts):
                if not winapi._u32.IsWindow(h):
                    self.ghosts.pop(h, None)
                    self.__dict__.get("_occluded_ghosts", set()).discard(h)
                    self.__dict__.get("_occluded_rects", {}).pop(h, None)
                    self.__dict__.get("_occluded_above", {}).pop(h, None)
            if awake:
                for h in list(awake):
                    if not winapi._u32.IsWindow(h):
                        awake.discard(h)
            if had_bg and not self.ghosts and not awake:
                if getattr(self, "parker", None):
                    self.parker.stop()
                occ = self.__dict__.get("occlusion")
                if occ is not None and occ.active:
                    occ.release()
        reg = self.__dict__.get("reg")
        flat = self.__dict__.get("flat")
        last = self.__dict__.get("last")
        canvas = self.__dict__.get("canvas")
        dlg_owners = self.__dict__.get("_dialog_owners")
        tracked = set()
        if reg is not None:
            tracked |= set(reg.current) | set(reg.snap)
        for cache in (flat, last, canvas):
            if isinstance(cache, dict):
                tracked |= set(cache)
        if isinstance(dlg_owners, dict):
            tracked |= set(dlg_owners)
        cur_win = self.__dict__.get("_win_hwnd", 0)
        cur_alive = bool(cur_win and self._alive(self.win))
        dead = [h for h in tracked if isinstance(h, int) and not (cur_alive and h == cur_win) and not winapi._u32.IsWindow(h)]
        if not dead:
            return
        for h in dead:
            if reg is not None:
                reg.drop(h)
            if isinstance(flat, dict):
                flat.pop(h, None)
            if isinstance(last, dict):
                last.pop(h, None)
            if isinstance(canvas, dict):
                canvas.pop(h, None)
            if isinstance(dlg_owners, dict) and h in dlg_owners:
                owner = dlg_owners[h]
                if not (h == cur_win and owner and winapi._u32.IsWindow(owner)):
                    dlg_owners.pop(h, None)
        if isinstance(dlg_owners, dict):
            dead_set = set(dead)
            for k in [k for k, v in dlg_owners.items() if v in dead_set]:
                dlg_owners.pop(k, None)

    def release_idle(self, idle):
        """Parked windows stay parked between the steps of a task: re-minimizing and restoring a browser on every
        step made Chromium re-activate itself over the user's window. They go back once the agent has not used
        them for `idle` seconds (done() releases them at once)."""
        with self._glock():
            if self.has_bg_state() and time.monotonic() - self.last_ghost_use > idle:
                self.release_ghosts()
                self.unlock_windows(clear_claims=True)
                return True
            return False

    def release_ghosts(self):
        """Restore all ghosted windows back to their original WINDOWPLACEMENT and release OcclusionKeeper. A window
        that fails does not leave the others away: it stays parked for the next try. -> those windows."""
        failed = []
        try:
            locks = self.__dict__.get("locks")
            skip = {h for h in list(inputs.fake_active) if self._other_session(h)} if locks is not None else ()
            inputs.release_page_focus(skip=skip, sync=locks is not None)
        except Exception:
            pass  # the windows go back all the same
        self.__dict__.get("_driven_hwnds", set()).clear()
        with self._glock():
            awake = self.__dict__.get("_awake_bg")
            if awake:
                for h in list(awake):
                    awake.discard(h)
                    try:
                        self._unpark(h)
                    except Exception:
                        pass  # only its dialogs: the window itself never left its place
            for h in list(self.ghosts):
                known = [(k, x[h]) for k in ("ghosts", "_occluded_rects", "_occluded_above")
                         if h in (x := self.__dict__.get(k) or {})]
                covered = h in self.__dict__.get("_occluded_ghosts", ())
                try:
                    self.unghost(h, minimize=True)
                except Exception:
                    failed.append(h)
                    for k, v in known:  # unghost() forgets the window before it moves it
                        self.__dict__[k].setdefault(h, v)
                    if covered:
                        self._occluded_ghosts.add(h)
            if not self.ghosts and getattr(self, "parker", None):
                self.parker.stop()
            occ = self.__dict__.get("occlusion")
            if occ is not None:
                occ.release()
            if failed:
                self.last_ghost_use = time.monotonic()  # release_idle() tries again, not at once
                if getattr(self, "parker", None):
                    self.parker.start()
        return failed

    def _back_minimized(self, h):
        """Parked window h will go back minimized, also one that was found open."""
        if h in self.__dict__.get("_occluded_ghosts", ()):
            self._occluded_ghosts.discard(h)
            self.__dict__.get("_occluded_rects", {}).pop(h, None)
            self.__dict__.get("_occluded_above", {}).pop(h, None)
        wp0 = self.ghosts.get(h)
        if isinstance(wp0, winapi._WP) and wp0.showCmd != 2:  # also one that another session found open
            if wp0.showCmd == 3:
                wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
            wp0.showCmd = 2
            self.ghosts[h] = wp0

    def put_away(self, h):
        """The user minimized parked window h and no task needs it: it stays minimized, and opens in its place."""
        with self._glock():
            if h in self.ghosts:
                self._back_minimized(h)
                self.unghost(h, minimize=True)

    def minimize(self, target=None):
        """Put a window into background Ghost Mode (minimized/invisible to the user, active for winhands)."""
        self.acted = True
        if target is None:
            self._target_there()
        w = self.resolve(target)
        h = w.NativeWindowHandle
        with self._glock():
            self._back_minimized(h)
            if h not in self.ghosts:
                if not winapi._u32.IsIconic(h):
                    wp0 = winapi._WP(ctypes.sizeof(winapi._WP))
                    winapi._u32.GetWindowPlacement(h, ctypes.byref(wp0))
                    if winapi._u32.IsZoomed(h):
                        wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
                    wp0.showCmd = 2     # SW_SHOWMINIMIZED
                    self.ghosts[h] = parking._sane_placement(wp0)
                    try:
                        winapi._dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)
                    except Exception:
                        pass
                    self._mark_internal_min(h)
                    # SW_MINIMIZE hands the foreground to the next window; SW_SHOWMINNOACTIVE leaves the user's alone
                    winapi._u32.ShowWindow(h, 6 if getattr(winapi._u32, "GetForegroundWindow", lambda: h)() == h else 7)
                self.ensure_ghost(h)
        self.win = w
        return f'{w.Name} (minimized/background)'

    # --- windows ---
    def _window(self, h):
        """The control of a window, or None when it was closed (also while we were asking)."""
        try:
            return self.auto.ControlFromHandle(h)
        except Exception as err:
            if not is_gone(err):
                raise
            return None

    def _wins(self):
        out = {}
        for h in winapi._top_hwnds():
            if h not in self.hidden and (winapi._title(h) or winapi._modal(h)):
                w = self._window(h)
                if w:
                    out[h] = w
        if not out:
            for w in self.auto.GetRootControl().GetChildren():
                try:
                    h = w.NativeWindowHandle
                except Exception:
                    continue
                if h and h not in self.hidden:
                    out[h] = w
        return out

    @staticmethod
    def _usable(w):
        """A real app window: readable, and not a shell toast/flyout that popped up meanwhile."""
        try:
            return w.Name is not None and winapi._exe(w.ProcessId).lower() not in common.SHELL_HOSTS
        except Exception:
            return False

    @staticmethod
    def _alive(w):
        try:
            return w is not None and bool(winapi._u32.IsWindow(w.NativeWindowHandle))
        except Exception:
            return False

    @staticmethod
    def _win_name(w, h=0):
        try:
            return w.Name or ""
        except Exception:
            return winapi._title(h) if h else ""

    def _guard(self, w):
        nm = self._win_name(w)
        if any(d in nm.lower() for d in self.deny):
            raise PermissionError(f"window {nm!r} is on the denylist")

    def deny_window(self, h):
        """For input that names no element, only a point or a handle: refuse a denylisted window."""
        nm = winapi._title(winapi._u32.GetAncestor(h, 2) or h)  # GA_ROOT
        if any(d in nm.lower() for d in self.deny):
            raise PermissionError(f"window {nm!r} is on the denylist: nothing was sent to it")

    def deny_region(self, region=None):
        """For a capture of the screen, which shows whatever is there: refuse one with a denylisted window in view."""
        x0, y0, x1, y1 = region or winapi._virtual_bounds()
        for h in winapi._top_hwnds():
            nm = winapi._title(h)
            if not any(d in nm.lower() for d in self.deny) or winapi._u32.IsIconic(h):
                continue
            r = ctypes.wintypes.RECT()
            if not winapi._frame_rect(h, r):  # (without the invisible border, which reaches the next monitor)
                continue
            seen = (max(x0, r.left), max(y0, r.top), min(x1, r.right), min(y1, r.bottom))
            if winapi._is_cloaked(h) or not winapi._in_sight(h, seen):
                continue
            raise PermissionError(f"window {nm!r} is on the denylist and is in view there: use a region without it, or "
                                  "observe(target=...) the window to work in")

    def resolve(self, target=None):
        """hwnd int, title substring, or None (current target, else foreground window)."""
        self.check_ghosts()
        if isinstance(target, int):
            w = self._window(target)
            if not w:
                raise LookupError(f"no window with hwnd {target}: it was closed; see windows()")
        elif target:
            t = target.lower()
            ws = [self._window(h) for h in winapi._enum_titles(t) if h not in self.hidden]
            ws = [w for w in ws if w]
            if not ws:
                ws = [w for w in self._wins().values() if t in (w.Name or "").lower()]
            if not ws:
                raise LookupError(f"no window matching {target!r}; see windows()")
            cur_h = self.win.NativeWindowHandle if self._alive(self.win) else 0
            fg = winapi._u32.GetForegroundWindow()
            w = next((x for x in ws if x.NativeWindowHandle == cur_h),
                     next((x for x in ws if x.NativeWindowHandle == fg), ws[0]))
        elif self._alive(self.win):
            w = self.win
        else:
            owner = self._live_owner()
            w = self._window(owner) if owner else None
            if w:
                self.win = w  # from now on the owner is the target: the next step must not look for the dialog again
            else:
                fg_ctl = self.auto.GetForegroundControl()
                w = fg_ctl.GetTopLevelControl() if fg_ctl else None
                if not w:
                    fg = winapi._u32.GetForegroundWindow()
                    w = self._window(fg) if fg else next(iter(self._wins().values()), None)
                    if not w:
                        raise LookupError("no foreground window found; specify target")
        self._guard(w)
        self.lock_window(w.NativeWindowHandle)
        self.ensure_ghost(w.NativeWindowHandle)  # first: a minimized/occluded owner hides its dialogs until parked
        redirected = False
        for _ in range(4):  # a modal dialog disables its owner: act on the dialog (pickers can nest a confirm box)
            if winapi._u32.IsWindowEnabled(w.NativeWindowHandle):
                break
            dlg = winapi._dialog_of(w.NativeWindowHandle)
            if not dlg:
                break
            self.__dict__.setdefault("_dialog_owners", {})[dlg] = w.NativeWindowHandle
            if getattr(self, "parker", None) and self.parker.running():
                self._park_dialog(dlg)  # already showing when its owner was parked, or missed by the hook
            w = self.auto.ControlFromHandle(dlg)
            redirected = True
        if redirected:
            self._guard(w)
            self.lock_window(w.NativeWindowHandle)
            self.ensure_ghost(w.NativeWindowHandle)
        return w

    def target_closed(self):
        """The target window was closed and nothing took its place: resolve() would answer the window in front."""
        dead = self.__dict__.get("_win_hwnd", 0)
        return bool(dead and not winapi._u32.IsWindow(dead))

    def _target_lost(self):
        """In the background, the target window was closed and it was not a dialog, which goes on in its owner."""
        return bool(inputs.virtual and self.input_lost())

    def _live_owner(self):
        """The open window that a closed target dialog belonged to, else 0."""
        owner = self.__dict__.get("_dialog_owners", {}).get(self.__dict__.get("_win_hwnd", 0), 0)
        return owner if owner and winapi._u32.IsWindow(owner) and not self._claimed(owner) else 0  # not another session's

    def live_hwnd(self):
        """inputs.target_hwnd: the window that raw input goes to. A closed dialog goes on in its owner."""
        if self._alive(self.win):
            return self.win.NativeWindowHandle
        return self._live_owner() if self.target_closed() else 0

    def input_lost(self):
        """inputs.target_closed: the target was closed and there is no owner to go on in."""
        return self.target_closed() and not self._live_owner()

    def _target_there(self):
        """Before an action that names no window: never in the user's window because ours was closed."""
        if self._target_lost():
            raise inputs.TargetClosed()

    @staticmethod
    def _info(w):
        return {"title": w.Name or "", "hwnd": w.NativeWindowHandle, "exe": winapi._exe(w.ProcessId)}

    def target_info(self):
        return self._info(self.win) if self._alive(self.win) else None

    def foreground_info(self):
        """Top-level window that has the keyboard focus right now (where keys really land)."""
        fg = winapi._u32.GetForegroundWindow()
        targeted = self._alive(self.win) and self.win.NativeWindowHandle == fg
        h = fg if targeted else winapi._root_owner(fg)  # GA_ROOTOWNER: an untargeted dialog counts as its owner
        if not h:
            return None
        return {"title": winapi._title(h), "hwnd": h, "exe": winapi._exe(winapi._pid(h))}

    def route_note(self, since):
        """route_line, but only when this run injected real input (inputs.last >= since)."""
        if inputs.last[0] < since:
            return ""
        return route_line(self.target_info(), self.foreground_info())

    def _chat_guard(self, w=None, real=False):
        """Enter in a chat app sends the message: needs run(..., confirm=True) after asking the user.
        In background virtual mode (not real), Enter goes only to the target window `w` — never block it
        just because the user happens to have Discord/WhatsApp/Teams open in the foreground.
        Never block Win32 file/open/save dialogs (#32770) whose title happens to include the site name."""
        if self.confirmed:
            return
        tgt = self._info(w or self.resolve())
        infos = (tgt,) if (inputs.virtual and not real) else (self.foreground_info(), tgt)
        for i in infos:
            if i:
                self._enter_asks(i["hwnd"], i["exe"], i["title"])

    @staticmethod
    def _enter_asks(h, exe, title):
        if winapi._class_name(h) != "#32770" and is_chat(exe, title):
            raise common.GuardBlocked(f"Enter would go to chat app {title!r} ({exe}): "
                               "ask the user, then run(..., confirm=True)")

    def enter_guard(self, h):
        """_chat_guard for the helpers that send keys to a window without naming an element (press, vkey, vtext...)."""
        if h and not self.confirmed:
            h = winapi._u32.GetAncestor(h, 2) or h  # GA_ROOT
            self._enter_asks(h, winapi._exe(winapi._pid(h)), winapi._title(h))

    def _break_guard(self, text, w=None, real=False):
        """A line break that is typed is an Enter: in a chat app it sends what came before it."""
        if "\n" in text or "\r" in text:
            self._chat_guard(w, real=real)

    def _risky_guard(self, rec):
        if risky(rec["name"]) and rec.get("role") not in common.NON_RISKY_CLICK_ROLES and not self.confirmed:
            raise common.GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")

    def windows(self):
        """Top-level windows: hwnd, title, exe, bounds, state (pure Win32, zero COM calls)."""
        self.check_ghosts()
        fg, out = winapi._u32.GetForegroundWindow(), []
        occ = self.__dict__.get("_occluded_ghosts", ())
        if "_wins" in self.__dict__:
            rows = []
            for h, w in self._wins().items():
                try:
                    nm = w.Name
                    if not nm:
                        continue
                    r = w.BoundingRectangle
                    rows.append((h, nm, (r.left, r.top, r.right, r.bottom)))
                except Exception:
                    continue
        else:
            rows = []
            hidden = self.__dict__.get("hidden") or ()
            r = ctypes.wintypes.RECT()
            for h in winapi._top_hwnds():
                if h in hidden:
                    continue
                nm = winapi._title(h)
                if not nm:
                    continue
                if not winapi._u32.GetWindowRect(h, ctypes.byref(r)):
                    continue
                rows.append((h, nm, (r.left, r.top, r.right, r.bottom)))
        listed, popups = {row[0] for row in rows}, {}
        for h, nm, _ in rows:
            main = winapi._popup_owner(h)
            if main in listed:  # a browser's bubble is part of its window, not one more window
                popups.setdefault(main, []).append((h, nm))
        bubbles = {h for own in popups.values() for h, _ in own}
        for h, nm, (rl, rt, rr, rb) in rows:
            if h in bubbles:
                continue
            st = ("background (ghost)" if h in occ
                  else "min (ghost)" if h in self.ghosts else "min" if winapi._u32.IsIconic(h)
                  else "max" if winapi._u32.IsZoomed(h) else "normal")
            other = self._other_session(h)
            peer = (f' [{"busy" if other["state"] == "busy" else "in use by"} pid={other["pid"]}]' if other else "")
            out.append(f'hwnd={h} "{_clip(nm)}" exe={winapi._exe(winapi._pid(h))} '
                       f'[{rl},{rt},{rr},{rb}] {st}{" foreground" if h == fg else ""}{peer}'
                       + "".join(f' popup: hwnd={p} "{_clip(t)}"' for p, t in popups.get(h, ())))
        return "\n".join(out)

    def mark(self):
        self.acted = False
        self._run_consent = bool(inputs.consent)
        self.before = set(winapi._top_hwnds()) - self.hidden
        self._seen_at_mark = frozenset(self.before)

    def _popups(self, w):
        """Owned dialogs and same-process menus shown as separate top-level windows (fast Win32 filter)."""
        h, pid, out = w.NativeWindowHandle, winapi._pid(w.NativeWindowHandle), []
        for ph in winapi._top_hwnds():
            if ph != h and ph not in self.hidden and not winapi._modal(ph):
                if winapi._root_owner(ph) == h or (winapi._pid(ph) == pid and winapi._class_name(ph) == "#32768"):
                    p = self.auto.ControlFromHandle(ph)
                    if p:
                        out.append(p)
        return out

    # --- snapshot ---
    @staticmethod
    def _v(e, pid, default):
        try:
            v = e.GetCachedPropertyValue(pid)
        except Exception:
            return default
        return v if isinstance(v, (bool, int, float, str, tuple)) else default

    def _node(self, e):
        try:
            r = e.CachedBoundingRectangle
            rect = (r.left, r.top, r.right, r.bottom)
        except Exception:
            rect = (0, 0, 0, 0)
        v = lambda pid, d=None: self._v(e, pid, d)
        exp_ok, tog_ok, sel_ok = bool(v(common.P_EXPAND_OK, False)), bool(v(common.P_TOGGLE_OK, False)), bool(v(common.P_SEL_OK, False))
        exp = v(common.P_EXPAND) if exp_ok else None
        tog = v(common.P_TOGGLE) if tog_ok else None
        sel = v(common.P_SELECTED) if sel_ok else None
        val = v(common.P_VALUE, "") if v(common.P_VALUE_OK, False) else ""
        rid = v(common.P_RID, None)
        try:
            ct_id = e.CachedControlType
        except Exception:
            ct_id = v(common.P_TYPE, 0)
        try:
            name = e.CachedName or ""
        except Exception:
            name = str(v(common.P_NAME, "") or "")
        try:
            focused = bool(e.CachedHasKeyboardFocus)
        except Exception:
            focused = bool(v(common.P_FOCUS, False))
        try:
            enabled = bool(e.CachedIsEnabled)
        except Exception:
            enabled = bool(v(common.P_ENABLED, True))
        return {"rid": tuple(rid) if rid else (id(e),),
                "role": role_name(self.ct.get(ct_id, "CustomControl")),
                "name": name, "value": str(val or ""),
                "rect": rect, "focused": focused,
                "enabled": enabled, "selected": bool(sel) if sel is not None else None,
                "checked": {0: "off", 1: "on", 2: "mixed"}.get(tog),
                "expanded": {0: False, 1: True, 2: True}.get(exp),
                "settable": bool(v(common.P_VALUE_OK, False)) and not v(common.P_READONLY, True),
                "scrollable": bool(v(common.P_SCROLL_OK, False)), "invoke": bool(v(common.P_INVOKE, False)),
                "sel_ok": sel_ok, "toggle_ok": tog_ok, "expand_ok": exp_ok,
                "legacy": bool(v(common.P_LEGACY_OK, False)),
                "el": e, "children": []}

    def _walk(self, e):
        n = self._node(e)
        try:
            kids = e.GetCachedChildren()
        except Exception as err:
            if type(err).__name__ == "COMError":
                return n
            raise
        if kids:
            out = []
            for i in range(kids.Length):
                try:
                    out.append(self._walk(kids.GetElement(i)))
                except Exception as err:
                    if type(err).__name__ == "COMError":
                        continue
                    raise
            n["children"] = out
        return n

    def _walk_resilient(self, e, step_cr, deadline, budget, depth=0):
        """Level-by-level UIA walk used when Chromium's full-subtree BuildUpdatedCache raises COMError
        (e.g. E_FAIL -2147467259 on heavy multi-tab Power Apps/SharePoint windows): skips only the
        unresponsive/mutating child instead of crashing the entire browser observation."""
        cached = e.BuildUpdatedCache(step_cr)
        n = self._node(cached)
        budget[0] -= 1
        if depth >= 28 or budget[0] <= 0 or time.monotonic() > deadline:
            return n
        try:
            kids = cached.GetCachedChildren()
        except Exception:
            return n
        if kids:
            out = []
            for i in range(kids.Length):
                if budget[0] <= 0 or time.monotonic() > deadline:
                    break
                try:
                    out.append(self._walk_resilient(kids.GetElement(i), step_cr, deadline, budget, depth + 1))
                except Exception:
                    continue
            n["children"] = out
        return n

    def _tree(self, w, ghost=False):
        h = w.NativeWindowHandle
        use_g = ghost or self._is_ghost(h) or h in self.__dict__.get("_awake_bg", ())
        cr = getattr(self, "cr_ghost", self.cr) if use_g else self.cr
        try:
            raw = self._walk(w.Element.BuildUpdatedCache(cr))
        except Exception as err:
            if type(err).__name__ != "COMError":
                raise
            time.sleep(0.12)
            h = getattr(w, "NativeWindowHandle", 0)
            w2 = (self.auto.ControlFromHandle(h) if h and getattr(self, "auto", None) else None) or w
            try:
                raw = self._walk(w2.Element.BuildUpdatedCache(cr))
            except Exception as err2:
                step_cr = getattr(self, "cr_ghost_step", None) if use_g else getattr(self, "cr_step", None)
                if type(err2).__name__ != "COMError" or step_cr is None:
                    raise
                raw = self._walk_resilient(w2.Element, step_cr, time.monotonic() + 2.5, [2500])
        x0, y0, x1, y1 = raw["rect"]
        raw["children"] = _prune_list(raw["children"], max(1, (x1 - x0) * (y1 - y0)))
        return collapse_lists(raw)

    def _snap(self, w):
        """Tree of the window + its popups; assigns ids (snapshot-bound) -> (trees, flat)."""
        h = w.NativeWindowHandle
        self.ensure_ghost(h)
        g = self._is_ghost(h)
        main = self._tree(w, g)
        if self._wake_page(h, main):
            for delay in (0.05, 0.08, 0.12, 0.15):
                time.sleep(delay)
                main = self._tree(w, g)
                if not _needs_wake(main):
                    break
            if _needs_wake(main) and not g and h in self.__dict__.get("_awake_bg", ()):
                # OOPIF UIA still collapsed after OcclusionKeeper cycle: run one non-topmost edge-peek / frame flush
                self._pulse_wake(h, hold=0.24, allow_occ=False)
                for delay in (0.06, 0.10):
                    time.sleep(delay)
                    main = self._tree(w, g)
                    if not _needs_wake(main):
                        break
            if _needs_wake(main):
                # Still blank (e.g. OAuth popup / slow SPA still loading over network): allow future wake after cooldown
                self.__dict__.get("woken", {}).pop((h, winapi._title(h)), None)
            else:
                self.__dict__.setdefault("_refilled", set()).update(k for k in self.__dict__.get("woken", ()) if k[0] == h)
        else:
            dirty = self.__dict__.get("_occ_dirty")
            if dirty and h in dirty and winapi._class_name(h) == "Chrome_WidgetWin_1":
                occ = self.__dict__.get("occlusion")
                if occ is not None and occ.active and (g or h in self.__dict__.get("_awake_bg", ())):
                    dirty.discard(h)
                    if hasattr(occ, "cycle"):
                        if occ.cycle(gap_ms=45, follow_ms=100) is not False:
                            time.sleep(0.09)
                            main = self._tree(w, g)
                    else:
                        occ.poke()
                elif winapi._is_occluded(h, ghost=g):
                    dirty.discard(h)
                    self._pulse_wake(h)
                    for delay in (0.04, 0.06, 0.08):
                        time.sleep(delay)
                        main = self._tree(w, g)
                        if not _needs_wake(main):
                            break
        trees = [main]
        for p in self._popups(w):
            t = self._tree(p, g)
            if winapi._popup_owner(p.NativeWindowHandle):
                for n in all_nodes(t):
                    n["popup"] = p.NativeWindowHandle
            trees.append(t)
        for t in trees:
            self._annotate_clip(t)
        flat = [n for t in trees for n in all_nodes(t)]
        if winapi._class_name(h) == "Chrome_WidgetWin_1":
            docs = _top_docs(main)
            if docs:  # the browser's own buttons ("Cerrar", "Volver") must not pass for the page's
                page = {id(n) for doc in docs for n in all_nodes(doc)}
                for n in all_nodes(main):
                    n["frame"] = id(n) not in page
        wo = (main["rect"][0], main["rect"][1])
        for n in flat:
            n["win_origin"] = wo
        self.reg.assign(h, flat)
        self.flat[h] = flat
        return trees, flat

    @classmethod
    def _annotate_clip(cls, node, clip_y=None):
        """Propagate the tightest visible vertical viewport (y0, y1) down the UIA tree so scrolled-out
        tree/list items whose container translated above its parent viewport are detected as clipped."""
        role = node["role"]
        r = node["rect"]
        my_clip = clip_y
        if role in ("window", "document", "pane", "group") and r[3] - r[1] >= 80 and r[2] - r[0] >= 80:
            my_clip = (max(clip_y[0], r[1]), min(clip_y[1], r[3])) if clip_y else (r[1], r[3])
        elif role in ("tree", "list", "table") and r[3] - r[1] >= 80:
            if clip_y and r[1] < clip_y[0]:
                my_clip = clip_y  # tree translated upward inside a fixed scroll viewport (e.g. Power Apps group)
            else:
                my_clip = (max(clip_y[0], r[1]), min(clip_y[1], r[3])) if clip_y else (r[1], r[3])
        if my_clip and my_clip[1] > my_clip[0]:
            node["clip_y"] = my_clip
        for ch in (*node.get("children", ()), *node.get("inner", ()), *node.get("overflow", ())):
            cls._annotate_clip(ch, my_clip)

    def _reset_wake(self, h=None):
        """Allow _wake_page / occluded flush to refresh a covered Chromium window after navigation, reload or action."""
        if h is not None:
            self.__dict__.setdefault("_occ_dirty", set()).add(h)
        woken = self.__dict__.get("woken")
        if not woken:
            return
        if h is None:
            woken.clear()
            return
        for k in [k for k in woken if k[0] == h]:
            woken.pop(k, None)

    def ensure_ready(self, h):
        """Prepare a window for PrintWindow / OCR: keeps background/minimized windows awake and flushes dirty
        occluded Chromium windows so screenshots never return stale frames."""
        self.lock_window(h)
        res = self.ensure_ghost(h)
        dirty = self.__dict__.get("_occ_dirty")
        if dirty and h in dirty and winapi._class_name(h) == "Chrome_WidgetWin_1":
            occ = self.__dict__.get("occlusion")
            if occ is not None and occ.active and (h in self.ghosts or h in self.__dict__.get("_awake_bg", ())):
                dirty.discard(h)
                if hasattr(occ, "cycle"):
                    if occ.cycle(gap_ms=45, follow_ms=100) is not False:
                        time.sleep(0.09)
                else:
                    occ.poke()
            elif winapi._is_occluded(h, ghost=h in self.ghosts):
                dirty.discard(h)
                self._pulse_wake(h)
                time.sleep(0.06)
        return res

    def _pulse_wake(self, h, hold=0.24, allow_occ=True):
        """Zero-focus-steal visibility wake to flush an occluded Chromium window's Blink/OOPIF UIA tree.
        Prefers OcclusionKeeper (cycle HIDE->SHOW if already awake, else acquire SHOW: zero window movement).
        Falls back to 1px virtual-edge peek (or in-place SWP_FRAMECHANGED when OcclusionKeeper is active on a
        single monitor) and min/restore only when OcclusionKeeper is absent."""
        occ = self.__dict__.get("occlusion")
        if allow_occ and occ is not None:
            if occ.active and hasattr(occ, "cycle"):
                if occ.cycle(gap_ms=45, follow_ms=100):
                    self.last_ghost_use = time.monotonic()
                    time.sleep(max(0.08, min(hold, 0.16)))
                    return
            elif occ.acquire(pulse=True, follow_ms=80):
                self.last_ghost_use = time.monotonic()
                time.sleep(min(hold, 0.12))
                return
        if h in self.ghosts:
            r0 = ctypes.wintypes.RECT()
            if getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)) and r0.right > r0.left and r0.bottom > r0.top:
                w, hp = max(800, r0.right - r0.left), max(600, r0.bottom - r0.top)
                vx0, _, _, _ = winapi._virtual_bounds()
                gx, gy, z_after, _ = parking._pick_ghost_slot(w, hp, h=h)
                if (r0.left, r0.top) == (gx, gy):
                    # Already on the best uncovered edge: nudge 1px deeper (DWM visible frame stays 100% off-screen)
                    # and back to force Chromium's occlusion tracker to re-flush without ever touching the user's screen.
                    nx = gx - 1 if gx >= vx0 else gx + 1
                    if z_after == 1:
                        winapi._u32.SetWindowPos(h, 1, nx, gy, w, hp, 0x0010)
                    else:
                        winapi._slot_behind(h, z_after, nx, gy, w, hp, 0x0010)
                    time.sleep(min(hold, 0.12))
                    if z_after == 1:
                        winapi._u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
                        winapi._slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                else:
                    if z_after == 1:
                        winapi._u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
                        winapi._slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                    time.sleep(min(hold, 0.15))
                return
            self.unghost(h, minimize=True)
            self.ensure_ghost(h)
            return
        fg0 = winapi._u32.GetForegroundWindow()
        after = fg0 if (fg0 and fg0 != h) else 1  # fallback behind foreground, else HWND_BOTTOM
        r0 = ctypes.wintypes.RECT()
        have_r0 = bool(getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)))
        try:
            ths = winapi._top_hwnds()
            if h in ths:
                rx = ctypes.wintypes.RECT()
                h_top = bool(getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(h, -20) & 0x0008)
                for x in reversed(ths[:ths.index(h)]):
                    ex_x = getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(x, -20)
                    if (getattr(winapi._u32, "IsIconic", lambda _: 0)(x) or winapi._class_name(x) in winapi.SHELL_CLASSES
                            or (ex_x & 0x80000) or ((ex_x & 0x0008) and not h_top)):
                        continue
                    if not have_r0 or (getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(x, ctypes.byref(rx))
                                       and rx.left < r0.right and rx.right > r0.left
                                       and rx.top < r0.bottom and rx.bottom > r0.top):
                        after = x
                        break
        except Exception:
            pass
        w, hp = (r0.right - r0.left, r0.bottom - r0.top) if have_r0 else (0, 0)
        try:
            winapi._dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)   # DWMWA_TRANSITIONS_FORCEDISABLED
        except Exception:
            pass
        try:
            if w > 0 and hp > 0:
                gx, gy, z_after, uncovered = parking._pick_ghost_slot(w, hp, h=h)
                if uncovered:
                    # Pure SetWindowPos edge peek: keeps WS_MAXIMIZE, never minimizes, 0 focus steals, flushes OOPIF UIA
                    if z_after == 1:
                        winapi._u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
                        winapi._slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                    time.sleep(hold)
                    winapi._slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010)      # right back behind covering window
                    return
            if occ is not None and occ.active:
                # Single-monitor fully covered with OcclusionKeeper active: nudge frame in-place without minimizing
                winapi._u32.SetWindowPos(h, 0, 0, 0, 0, 0, 0x0037)  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
                if hasattr(occ, "cycle"):
                    occ.cycle(gap_ms=45, follow_ms=100)
                time.sleep(0.10)
                return
            # Fallback when every monitor edge is 100% fullscreen-covered: focus-preserving min/restore behind `after`
            wp0 = winapi._WP(ctypes.sizeof(winapi._WP))
            winapi._u32.GetWindowPlacement(h, ctypes.byref(wp0))
            zoomed0 = bool(winapi._u32.IsZoomed(h))
            self._mark_internal_min(h)
            winapi._u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE
            wp_clean = winapi._WP(ctypes.sizeof(winapi._WP), 0, 7, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
            winapi._u32.SetWindowPlacement(h, ctypes.byref(wp_clean))
            winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013)  # place behind `after` before restoring
            winapi._u32.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE (preserves wp0.rcNorm)
            if zoomed0:
                style = winapi._u32.GetWindowLongW(h, -16)
                winapi._u32.SetWindowLongW(h, -16, style | 0x01000000)
                if w > 0 and hp > 0:
                    winapi._slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010 | 0x0020)
                else:
                    winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013 | 0x0020)
            elif w > 0 and hp > 0:
                winapi._slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010)
            else:
                winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013)
            inputs.fake_active.discard(h)
        finally:
            try:
                winapi._dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)
            except Exception:
                pass

    def _wake_page(self, h, tree):
        """Chromium (Chrome, Edge, Brave, Electron apps) builds a page's tree only while it counts its window as
        visible, and a window parked off-screen or fully covered behind another window counts as occluded: the page
        area comes back as one blank canvas pane. A focus-preserving minimize/restore pulse wakes the renderer's
        AX tree (never activated, zero DWM animation). Resets after actions so reloads / cross-origin SPA
        navigations with the same title still wake; 1.5 s cooldown protects real canvas apps."""
        if winapi._class_name(h) != "Chrome_WidgetWin_1" or h == winapi._u32.GetForegroundWindow():
            return False
        woken = self.__dict__.setdefault("woken", {})
        refilled = self.__dict__.setdefault("_refilled", set())
        key = (h, winapi._title(h))
        if not _needs_wake(tree):
            if key in woken:
                refilled.add(key)  # it can go blank again with the same title: then it is woken again
            return False
        last_w = self.__dict__.setdefault("_wake_ts", {})
        now = time.monotonic()
        if now - last_w.get(h, 0.0) < 1.5:
            return False
        if key in woken and (key not in refilled or now - woken[key] < 15):  # 15 s: content that comes and goes
            return False
        refilled.discard(key)
        woken[key] = last_w[h] = now
        self.__dict__.get("_occ_dirty", set()).discard(h)
        self._pulse_wake(h, hold=0.30)  # initial wake of blank canvas pane needs ~300ms for heavy SPAs (WhatsApp/Power Apps)
        return True

    def observe(self, target=None, mode="tree"):
        """-> dict(text, canvas, hwnd, rect, exe)."""
        lost = target is None and self._target_lost()
        w = self.resolve(target)
        if not lost:  # with the target closed the window in front is shown, but only observe(target=...) works in it
            self.win = w
        h = w.NativeWindowHandle
        trees, flat = self._snap(w)
        lines = self.reg.lines([n for n in flat if not n.get("offlist")])
        exe = winapi._exe(winapi._pid(h))
        r = trees[0]["rect"]
        g_tag = (" (background)" if (h in self.__dict__.get("_occluded_ghosts", ()) or h in self.__dict__.get("_awake_bg", ()))
                 else " (minimized/background)" if h in self.ghosts else "")
        head = f'window "{_clip(w.Name or "")}" hwnd={h} exe={exe} [{r[0]},{r[1]},{r[2]},{r[3]}]{g_tag}'
        canvas = self.canvas[h] = canvas_like(flat if len(trees) == 1 else flatten(trees[0]), r)
        whole = None
        if mode == "diff" and h in self.last:
            body = diff(self.last[h], lines)
        else:
            trim = exe.lower() in browser.BROWSERS
            body = "\n".join(render(trim_browser_chrome(t) if trim else t, self.reg) if i == 0
                             else "popup:\n" + render(t, self.reg, 1) for i, t in enumerate(trees))
            whole = body
            body = cap_lines(body, SHOW_LINES, "find(), or observe(quiet=True) inside run(), for all")
            focused = next((self.reg.id_of(n) for n in flat if n["focused"]), None)
            if focused:
                body += f"\nfocused: {focused}"
                whole += f"\nfocused: {focused}"
        self.last[h] = lines
        locks = self.__dict__.get("locks")
        notice = locks.pop_notice(h) if locks is not None else None
        if notice:
            body = f"note: {notice}\n" + body
        if canvas:
            body += "\n(canvas/low-a11y window: pixels matter -> observe(mode='shot'|'ocr') or show())"
        self.__dict__["_fresh_obs"] = (h, head)
        if isinstance(self.__dict__.get("before"), set):
            self.before.add(h)
        text = head + "\n" + body
        return {"text": text, "full": text if whole is None else head + "\n" + whole, "canvas": canvas, "hwnd": h,
                "rect": r, "exe": exe}

    def _not_ours(self, nh, cur_h):
        """A window that appeared while we work on cur_h but must not become the target by itself: claimed by
        another session, owned by another window, or one more top-level window of the same browser (the user and
        every session share one browser process, so nothing tells who opened it)."""
        if not inputs.virtual or inputs.consent or self.__dict__.get("_run_consent"):
            return False
        if self._claimed(nh):
            return True
        own = getattr(winapi._u32, "GetWindow", lambda *a: 0)(nh, 4) or 0
        root = winapi._root_owner(nh) or 0
        if own or (root and root != nh):
            return cur_h not in (own, root)
        return winapi._class_name(cur_h).startswith("Chrome_WidgetWin_") and winapi._pid(nh) == winapi._pid(cur_h)

    def _claimed(self, h):
        locks = self.__dict__.get("locks")
        return bool(locks is not None and locks.other_active(h))

    def _skipped_windows(self):
        """Note about new windows that were not made the target, so the agent can pick one on purpose."""
        try:
            cur = self.win.NativeWindowHandle if self.win is not None else 0
            seen = self.__dict__.get("_seen_at_mark") or ()
            new = [h for h in winapi._top_hwnds() if h != cur and h not in seen and h not in self.hidden and winapi._title(h)
                   and cur and winapi._pid(h) == winapi._pid(cur) and self._not_ours(h, cur) and not self._claimed(h)
                   and not (getattr(winapi._u32, "GetWindow", lambda *a: 0)(h, 4) or 0)]
        except Exception:
            return ""
        return "".join(f'\nnew window, not the target: hwnd={h} "{_clip(winapi._title(h))}" (observe({h}) only if your '
                       "action opened it)" for h in new[:3])

    def after_action(self):
        """Validate step: full tree of a new unrelated window, else diff of the target (+popups)."""
        note = self._skipped_windows() if self.acted else ""
        return self._after_action() + note

    def _after_action(self):
        self.check_ghosts()
        try:
            if not self.acted:
                if getattr(self, "done_flag", False):
                    self.close_openers()
                    self.release_ghosts()
                    self.done_flag = False
                if self._alive(self.win):
                    h = self.win.NativeWindowHandle
                    g_tag = (" (background)" if (h in self.__dict__.get("_occluded_ghosts", ()) or h in self.__dict__.get("_awake_bg", ()))
                             else " (minimized/background)" if h in self.ghosts else "")
                    return f'window "{_clip(self.win.Name or "")}" hwnd={h}{g_tag} (no UI action)'
                return "(no UI action)"
            fresh = self.__dict__.get("_fresh_obs")
            alive = self._alive(self.win)
            fast = alive and self.canvas.get(self.win.NativeWindowHandle)  # games/canvases
            already = bool(fresh and alive and fresh[0] == self.win.NativeWindowHandle)
            if not already:
                time.sleep(0.03 if fast else 0.05)
            cur_hwnds = [h for h in winapi._top_hwnds() if h not in self.hidden and (winapi._title(h) or winapi._modal(h))]
            new_hwnds = [h for h in cur_hwnds if h not in self.before]
            if new_hwnds and alive and inputs.virtual and not (inputs.consent or self.__dict__.get("_run_consent")):
                # In background mode the user is actively using other apps (or another window of the same Chrome PID):
                # ignore unrelated processes, popups owned by OTHER windows of the same PID (e.g. "Editar marcador"),
                # and non-modal browser flyouts (downloads/translate) so they NEVER hijack self.win.
                cur_h = self.win.NativeWindowHandle
                cur_pid = winapi._pid(cur_h)
                fg_cur = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                fg_same_pid = bool(fg_cur and fg_cur != cur_h and cur_pid and winapi._pid(fg_cur) == cur_pid)
                related = []
                for nh in new_hwnds:
                    anc = winapi._root_owner(nh) or 0
                    own = getattr(winapi._u32, "GetWindow", lambda *a: 0)(nh, 4) or 0
                    owner = own or (anc if anc != nh else 0)
                    if owner == cur_h:
                        if winapi._modal(nh) or winapi._class_name(nh) == "#32770":
                            related.append(nh)
                        elif isinstance(self.__dict__.get("before"), set):
                            self.before.add(nh)
                    elif owner and owner != cur_h:
                        if isinstance(self.__dict__.get("before"), set):
                            self.before.add(nh)
                    elif cur_pid and winapi._pid(nh) == cur_pid and not fg_same_pid and not self._not_ours(nh, cur_h):
                        related.append(nh)
                    elif isinstance(self.__dict__.get("before"), set):
                        self.before.add(nh)
                new_hwnds = related
            new_hwnds = [h for h in new_hwnds if not self._claimed(h)]  # another session is working there
            lost = self._target_lost()
            if lost:  # as in find(): one more browser window may be the user's. Later runs did not lose the target
                told = self.__dict__.get("_lost_told") == self._win_hwnd
                new_hwnds = [h for h in new_hwnds if not told and winapi._exe(winapi._pid(h)).lower() not in browser.BROWSERS]
            new = [w for h in new_hwnds if (w := self._window(h))]
            if new and alive:
                owned = [w for w in new if winapi._root_owner(w.NativeWindowHandle) == self.win.NativeWindowHandle
                         and not winapi._modal(w.NativeWindowHandle)]  # menus get diffed; a dialog becomes the target
                if len(owned) < len(new):
                    fg = winapi._u32.GetForegroundWindow()
                    self.win = next((w for w in new if w.NativeWindowHandle == fg), new[-1])
                    return cap_lines(self.observe()["text"])
            elif new:
                self.win = new[-1]
                return cap_lines(self.observe()["text"])
            if not alive:
                owner = self._live_owner()
                if owner:
                    ow = self._window(owner)
                    if ow is not None:
                        self.win = ow
                        return "target window closed\n" + cap_lines(self.observe()["text"])
                if lost:
                    self._lost_told = self._win_hwnd
                    fg = winapi._u32.GetForegroundWindow()  # named only: its content is none of our business, and long
                    return ("target window closed: observe(target=...) before the next action; windows() lists the open "
                            f'ones. In front, maybe the user\'s: "{_clip(winapi._title(fg))}" hwnd={fg}')
                self.win = None
                return "target window closed\n" + cap_lines(self.observe()["text"])
            if fast:  # a canvas has no useful tree: skip the ~300 ms UIA diff
                return f'window "{_clip(self.win.Name or "")}" (canvas: tree diff skipped, use show() / ocr())'
            if already:  # observe() already ran after the last UI action in this run: skip duplicate UIA walk
                return f"{fresh[1]} (already observed in run)"
            known, t0 = self.win.NativeWindowHandle in self.__dict__.get("last", ()), time.monotonic()
            text = self.observe(mode="diff")["text"]
            if known and "\n(no change)" in text and time.monotonic() - t0 < 0.5:
                time.sleep(0.25)  # the effect may still be on its way: cheaper than another turn of the agent
                if not self._alive(self.win):
                    return self._after_action()  # the effect was to close it: told as such
                again = self.observe(mode="diff")["text"]
                notes = [x for x in text.splitlines() if x.startswith("note: ")]  # told once: not in the second text
                text = "\n".join([again, *notes])
            return text
        finally:
            self._run_consent = False
            if getattr(self, "done_flag", False):
                self.close_openers()
                self.release_ghosts()
            self.done_flag = False

    # --- element access (fail closed) ---
    def _rec(self, i):
        if isinstance(i, str):
            s = i.strip()
            if s.isdigit() and len(s) >= 2 and int(s) in self.reg.rec:
                i = int(s)
            else:
                raise common.StaleTarget(f"invalid id {i!r} (expected int; find() returns a string unless raw=True)")
        rec = self.reg.rec.get(i)
        if rec is None:
            raise common.StaleTarget(f"unknown id {i}; observe first")
        if i not in self.reg.current.get(rec["hwnd"], ()):
            raise common.StaleTarget(f"id {i} is not in the latest snapshot; observe again")
        return rec

    def _live(self, rec):
        h = rec["hwnd"]
        self.lock_window(h)
        was_ghost = self._is_ghost(h)
        self.ensure_ghost(h)
        just_ghosted = (not was_ghost) and self._is_ghost(h)
        e = rec["el"]
        try:
            for _ in range(6):
                r = e.CurrentBoundingRectangle
                if r.right > r.left or r.bottom > r.top:
                    break
                time.sleep(0.025)
            wr = ctypes.wintypes.RECT()
            wo = (wr.left, wr.top) if winapi._u32.GetWindowRect(h, ctypes.byref(wr)) else None
            return {"role": role_name(self.ct.get(e.CurrentControlType, "CustomControl")),
                    "name": e.CurrentName or "", "rect": (r.left, r.top, r.right, r.bottom),
                    "win_origin": wo, "just_ghosted": just_ghosted}
        except Exception:
            return None

    def _checked(self, i, need_rect=False, allow_container_rename=False):
        rec = self._rec(i)
        live = self._live(rec)
        check_name = not (allow_container_rename and rec.get("role") in (CONTAINERS | {"document"}))
        why = stale_reason(rec, live, need_rect, check_name=check_name)
        if why:
            raise common.StaleTarget(f"id {i} {why}; observe again")
        return rec, live

    def _match(self, flat, role, name, loose=False):
        r = role.lower().replace(" ", "") if role else None
        t = name.lower() if name else None
        hits = [n for n in flat if (not r or n["role"].replace(" ", "") == r) and
                (not t or t in " ".join([n["name"], n["value"], *n.get("extra", [])]).lower())]
        if t:
            # exact name, then name match, then value; the page before the browser's own buttons
            hits.sort(key=lambda n: (n["name"].lower() != t, t not in n["name"].lower(), bool(n.get("frame"))))
            if loose and not hits:
                hits = loose_hits([n for n in flat if not r or n["role"].replace(" ", "") == r], name)
                hits.sort(key=lambda n: (_fold(n["name"]) != _fold(name), bool(n.get("frame"))))
        return hits

    def find(self, role=None, name=None, raw=False, fresh=False):
        """Search the target window (+popups, + windows opened by this action). Uses the latest
        snapshot first (hits are re-validated live before any action), then a fresh one."""
        lost = self._target_lost()  # then only the windows this action opened count, not the one in front
        cur, hits, loose = 0, [], []  # loose: for when no window has the exact name
        if not lost:
            w = self.resolve()
            h = cur = w.NativeWindowHandle
            if not fresh and h in self.flat:
                hits = [n for n in self._match(self.flat[h], role, name) if self.reg.id_of(n) in self.reg.current[h]]
            if not hits:
                _, flat = self._snap(w)
                hits = self._match(flat, role, name)
                loose = [] if hits else self._match(flat, role, name, loose=True)
        if not hits:
            for h, x in self._wins().items():
                if h in self.before or h == cur:
                    continue
                # nothing tells who opened one more browser window: with the target closed it may be the user's
                if not (self._claimed(h) or winapi._exe(winapi._pid(h)).lower() in browser.BROWSERS if lost else self._not_ours(h, cur)):
                    _, f2 = self._snap(x)
                    hits = self._match(f2, role, name)
                    if hits:
                        self.win = x
                        break
        hits = hits or loose
        if lost and not hits:
            raise inputs.TargetClosed()
        ids = [self.reg.id_of(n) for n in hits]
        if raw:
            return ids
        lines = [node_line(i, n) for i, n in zip(ids, hits)]
        if len(lines) > FIND_LINES:
            lines[FIND_LINES:] = [f"... +{len(lines) - FIND_LINES} more (add name=, or raw=True for every id)"]
        return "\n".join(lines) or "(none)" + self._other_role(role, name)

    def _other_role(self, role, name):
        """Why a search found nothing: the same name under another role (an empty search box can be a group)."""
        if not role or not name:
            return ""
        flat = self.__dict__.get("flat", {}).get(getattr(self.resolve(), "NativeWindowHandle", 0), ())
        near = [f"""{self.reg.id_of(n)} {n['role']} "{_clip(n['name'])}\"""" for n in self._match(flat, None, name)[:3]]
        return f" with role={role}; same name: {', '.join(near)}" if near else ""

    def _instead(self, role, name):
        """For the error of a name that is not there: the same name in another role, else the most similar names."""
        try:
            other = self._other_role(role, name)
            if other or not name:
                return other
            flat = self.__dict__.get("flat", {}).get(getattr(self.resolve(), "NativeWindowHandle", 0), ())
            near = [f"""{self.reg.id_of(n)} {n['role']} "{_clip(n['name'], 120)}\"""" for n in similar_nodes(flat, name)]
            return f"; similar: {', '.join(near)}" if near else ""
        except Exception:
            return ""  # only a hint: the error it goes with matters more

    def _only_loose(self, ids, name):
        reg = self.__dict__.get("reg")
        return bool(ids and name and reg is not None and ids[0] in reg.rec and is_loose(reg.rec[ids[0]], name))

    def _inexact(self, ids, name):
        """The hit only contains the name ("Duplicate all" for "Duplicate") or differs in accents."""
        reg = self.__dict__.get("reg")
        return bool(ids and name and reg is not None and ids[0] in reg.rec and not is_exact(reg.rec[ids[0]], name))

    def _being_opened(self, role, name, ids=()):
        """ids of an element that the previous action is still opening: polled for up to OPEN_WAIT, so agents need no
        sleep() between steps. ids: an inexact match, used only when the exact name does not come. With no recent action
        the screen is not about to change: those ids at once."""
        d = self.__dict__
        t = d.get("_acted_before")
        t0 = time.perf_counter()
        refresh = t0 + 1.5
        if t is not None and t0 - t < common.ACTED_LATELY:
            while (not ids or self._inexact(ids, name)) and time.perf_counter() - t0 < (common.EXACT_WAIT if ids else common.OPEN_WAIT):
                self.stop()
                time.sleep(0.15)
                if time.perf_counter() >= refresh:
                    refresh = float("inf")
                    self._wake_again()  # a covered page can go on showing an old tree
                try:
                    ids = self.find(role=role, name=name, raw=True, fresh=True)
                except inputs.TargetClosed:
                    ids = ()
                except Exception as err:
                    if type(err).__name__ != "COMError":
                        raise
        if not ids and not d.get("_reading"):
            d["_acted_at"] = None  # nothing was done, and the wait is over: the next missing name fails at once
        return ids

    def _id(self, i, name, role, anything=False):
        if i is not None:
            return i
        if not name and not role and not anything:
            raise ValueError("say which element: an id, name= or role= (the id given was None)")
        closed = None
        try:
            ids = self.find(role=role, name=name, raw=True)
        except inputs.TargetClosed as err:
            ids, closed = [], err  # the last action closed its window: the next one may still be on the way
        reg = self.__dict__.get("reg")
        if ids and reg is not None and ids[0] in reg.rec:
            if stale_reason(reg.rec[ids[0]], self._live(reg.rec[ids[0]]), need_rect=True):
                ids = self.find(role=role, name=name, raw=True, fresh=True)
        if not ids or self._inexact(ids, name):
            ids = self._being_opened(role, name, ids)
        if closed is not None and not ids:
            raise closed
        if not ids:
            raise LookupError(f"no element name={name!r} role={role!r}" + self._instead(role, name))
        return ids[0]

    def _ctl(self, rec):
        return self.auto.Control.CreateControlFromElement(rec["el"])

    def _top_of(self, rec):
        return self.auto.ControlFromHandle(rec["hwnd"])

    def _front(self, w=None):
        """Keys go to the foreground window: bring the target there (keeps maximized state).
        When Windows' foreground lock refuses, the last resort minimizes then restores/maximizes
        the window (it flickers); if that fails too, raises and sends no input."""
        w = w or self.resolve()
        h = w.NativeWindowHandle
        if parking._in_front(h):
            return
        parking._may_take_front()
        inputs.touch()  # stealing the foreground is real input: shared-mode guard applies
        if winapi._u32.IsIconic(h):
            winapi._u32.ShowWindow(h, 9)  # SW_RESTORE
        if not winapi._u32.SetForegroundWindow(h):
            zoomed = winapi._u32.IsZoomed(h)
            winapi._u32.ShowWindow(h, 6)                    # SW_MINIMIZE: lifts the foreground lock
            winapi._u32.ShowWindow(h, 3 if zoomed else 9)   # SW_MAXIMIZE / SW_RESTORE
        end = time.monotonic() + 0.25
        while not parking._in_front(h) and time.monotonic() < end:
            time.sleep(0.01)
        if not parking._in_front(h):
            raise RuntimeError(f"could not bring {w.Name!r} to front; input not sent")

    def detach_tab(self, rec, live):
        """Detach an unselected browser tab into its own minimized/background Ghost window so the user's
        active browser window never switches away from the tab they are viewing."""
        h = rec["hwnd"]
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        before_hwnds = set(winapi._top_hwnds())
        pt = ctypes.wintypes.POINT(cx, cy)
        winapi._u32.ScreenToClient(h, ctypes.byref(pt))
        lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
        winapi._u32.PostMessageW(h, 0x0204, 0x0002, lp)  # WM_RBUTTONDOWN (does not select the tab in Chromium)
        winapi._u32.PostMessageW(h, 0x0205, 0, lp)       # WM_RBUTTONUP
        w = self.auto.ControlFromHandle(h)
        popup = None
        t_end = time.perf_counter() + 0.4
        while time.perf_counter() < t_end:
            ps = self._popups(w)
            if ps:
                popup = ps[0]
                try:
                    winapi._dwm.DwmSetWindowAttribute(popup.NativeWindowHandle, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
                break
            time.sleep(0.005)
        if not popup:
            return False
        t_node = self._tree(popup, ghost=True)
        move_item = next((n for n in flatten(t_node) if n["role"] == "menu item" and
                          ("nueva ventana" in n["name"].lower() or "new window" in n["name"].lower())), None)
        if not move_item:
            winapi._u32.PostMessageW(popup.NativeWindowHandle, 0x0100, 0x1B, 0)  # VK_ESCAPE
            return False
        self._ctl(move_item).GetInvokePattern().Invoke(waitTime=0)
        h_new = None
        t_end = time.perf_counter() + 1.2
        while time.perf_counter() < t_end:
            cur = set(winapi._top_hwnds()) - before_hwnds - self.hidden
            new_br = [x for x in cur if winapi._class_name(x).startswith("Chrome_WidgetWin_") and winapi._title(x)]
            if new_br:
                h_new = new_br[0]
                try:
                    winapi._dwm.DwmSetWindowAttribute(h_new, 3, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
                break
            time.sleep(0.003)
        if not h_new:
            return False
        self.lock_window(h_new)
        wp0 = winapi._WP(ctypes.sizeof(winapi._WP))
        winapi._u32.GetWindowPlacement(h_new, ctypes.byref(wp0))
        if winapi._u32.IsZoomed(h_new):
            wp0.flags |= 2
        wp0.showCmd = 2
        self.ghosts[h_new] = wp0
        self.detached[h_new] = {"orig": h, "tab": rec["name"]}  # reattach_tabs() moves it back on done()
        self._mark_internal_min(h_new)
        winapi._u32.ShowWindow(h_new, 6)  # SW_MINIMIZE: hands foreground right back to user's window
        self.ensure_ghost(h_new)
        w_new = self.auto.ControlFromHandle(h_new)
        if w_new:
            self.win = w_new
            self.before.add(h_new)
            self._snap(w_new)
        return True

    def _wait_popup(self, h, skip=(), timeout=0.4):
        """First new popup (menu) of window h not in skip, cloaked so it never flashes on the user's screen."""
        w = self.auto.ControlFromHandle(h)
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            ps = [p for p in self._popups(w) if p.NativeWindowHandle not in skip]
            if ps:
                try:
                    winapi._dwm.DwmSetWindowAttribute(ps[0].NativeWindowHandle, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
                return ps[0]
            time.sleep(0.005)
        return None

    def _tabs(self, h, ghost=False):
        return [n for n in flatten(self._tree(self.auto.ControlFromHandle(h), ghost)) if n["role"] == "tab item"]

    def browser_tabs(self, target=None):
        """The tabs of a window of the user's browser, with ids for click(); None when the window is no browser."""
        if target is None and self._target_lost():
            raise inputs.TargetClosed()  # the window in front is the user's
        w = self.resolve(target)
        h = w.NativeWindowHandle
        if winapi._exe(winapi._pid(h)).lower() not in browser.BROWSERS:
            return None
        self.win = w
        self._snap(w)  # not observe(): what the last action changed has not been told yet
        tabs = [n for n in self.flat[h] if n["role"] == "tab item"]
        tabs = [n for n in tabs if self._is_strip_tab(h, n["rect"][1])] or tabs
        return (f'tabs of window "{_clip(w.Name or "")}" hwnd={h}:\n'
                + ("\n".join(node_line(self.reg.id_of(n), n) for n in tabs) or "(no tabs)"))

    def reattach_tabs(self):
        """Move every tab that click() detached back into the browser window it came from (at the end of its tab
        strip) and give the user back the tab they had active there. Called by done(). Returns a short report."""
        notes = []
        for h_new, info in list(self.detached.items()):
            if not winapi._u32.IsWindow(h_new):
                self.detached.pop(h_new, None)
                continue
            if not winapi._u32.IsWindow(info["orig"]):
                self.detached.pop(h_new, None)
                notes.append(f"tab {_clip(info['tab'])!r} stays in its own window: its browser window was closed")
                continue
            try:
                ok = self._move_tab_back(h_new, info["orig"])
            except Exception as e:
                ok = False
                notes.append(f"moving tab {_clip(info['tab'])!r} back failed: {e}")
            if ok:
                self.detached.pop(h_new, None)
                notes.append(f"tab {_clip(info['tab'])!r} moved back to its window")
            elif not notes or "failed" not in notes[-1]:
                notes.append(f"tab {_clip(info['tab'])!r} is still in its own window hwnd={h_new}")
        return "; ".join(notes)

    def _move_tab_back(self, h_new, orig):
        """Tab context menu > "Mover pestaña a otra ventana" / "Move tab to another window" > the original window
        (listed by its active tab: "<title> y 2 pestañas más"). Chromium selects the moved tab, so the tab the user
        was on is clicked again afterwards with the virtual mouse (UIA Select() would bring the browser to front)."""
        self.lock_window(orig)
        self.lock_window(h_new)
        sel = next((i for i, n in enumerate(self._tabs(orig)) if n.get("selected")), None)
        self.ensure_ghost(h_new)
        mine = self._tabs(h_new, ghost=True)
        if not mine:
            return False
        x0, y0, x1, y1 = mine[0]["rect"]
        pt = ctypes.wintypes.POINT((x0 + x1) // 2, (y0 + y1) // 2)
        winapi._u32.ScreenToClient(h_new, ctypes.byref(pt))
        lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
        winapi._u32.PostMessageW(h_new, 0x0204, 0x0002, lp)  # WM_RBUTTONDOWN / UP: the tab's context menu
        winapi._u32.PostMessageW(h_new, 0x0205, 0, lp)
        menu = self._wait_popup(h_new)
        if not menu:
            return False
        opened, done = [menu.NativeWindowHandle], False
        try:
            items = [n for n in flatten(self._tree(menu, ghost=True)) if n["role"] == "menu item"]
            move = next((n for n in items if any(k in n["name"].lower() for k in ("otra ventana", "another window"))), None)
            if move is None:
                return False
            self._ctl(move).GetExpandCollapsePattern().Expand(waitTime=0)
            sub = self._wait_popup(h_new, opened, 0.8)
            if sub is None:
                return False
            opened.append(sub.NativeWindowHandle)
            dests = [n for n in flatten(self._tree(sub, ghost=True)) if n["role"] == "menu item"]
            i = browser.window_entry([n["name"] for n in dests], winapi._title(orig))
            if i is None:
                return False
            self._ctl(dests[i]).GetInvokePattern().Invoke(waitTime=0)
            done = True
        finally:
            if not done:
                for ph in reversed(opened):
                    winapi._u32.PostMessageW(ph, 0x0100, 0x1B, 0)  # VK_ESCAPE closes what we opened
        end = time.perf_counter() + 2.0
        while winapi._u32.IsWindow(h_new) and time.perf_counter() < end:
            time.sleep(0.02)
        if winapi._u32.IsWindow(h_new):
            return False
        self.ghosts.pop(h_new, None)
        if sel is not None:
            end = time.perf_counter() + 1.0
            while time.perf_counter() < end:
                tabs = self._tabs(orig)
                if sel < len(tabs) and len(tabs) > sel + 1 and tabs[-1].get("selected"):
                    x0, y0, x1, y1 = tabs[sel]["rect"]
                    inputs.vclick_at((x0 + x1) // 2, (y0 + y1) // 2, hwnd=orig)
                    time.sleep(0.12)  # let Chromium finish switching active tab renderer before unlocking orig
                    if winapi._class_name(orig) == "Chrome_WidgetWin_1" and winapi._is_occluded(orig, ghost=orig in self.__dict__.get("ghosts", ())):
                        self._pulse_wake(orig)  # wake HIDDEN->OCCLUDED tab renderer so clicks/focus work
                    break
                if sel < len(tabs) and tabs[sel].get("selected"):
                    break
                time.sleep(0.05)
        return True

    @staticmethod
    def _row_label(rec):
        """Header label child of a tree item (needed when a container tree item's rect spans all children)."""
        if rec.get("role") != "tree item":
            return None
        return next((ch for ch in rec.get("children", ())
                     if ch["role"] in ("edit", "text") and ch["rect"][3] > ch["rect"][1]), None)

    @classmethod
    def _row_center(cls, rec, live):
        """Click point for an element; for a tree item whose rect spans all children, aim at its header label row
        so clicks track both window relocation and inner tree scrolling without hitting side buttons or nav rails."""
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if rec["role"] == "tree item":
            rr = rec.get("rect")
            ro, lo = rec.get("win_origin"), live.get("win_origin")
            dx = (x0 - rr[0]) if rr else ((lo[0] - ro[0]) if (ro and lo) else 0)
            dy = (y0 - rr[1]) if rr else ((lo[1] - ro[1]) if (ro and lo) else 0)
            lbl = cls._row_label(rec)
            if lbl:
                cx = max(x0, min(x1, (lbl["rect"][0] + lbl["rect"][2]) // 2 + dx))
                cy = max(y0, min(y1, (lbl["rect"][1] + lbl["rect"][3]) // 2 + dy))
            elif y1 - y0 > 50:
                cy = y0 + 18
        return cx, cy

    def _viewport_y(self, rec, live):
        h = rec["hwnd"]
        x0, _, x1, _ = live["rect"]
        ro, lo = rec.get("win_origin"), live.get("win_origin")
        dx = (lo[0] - ro[0]) if (ro and lo) else 0
        dy = (lo[1] - ro[1]) if (ro and lo) else 0
        clip_y = rec.get("clip_y")
        if clip_y:
            return clip_y[0] + dy, clip_y[1] + dy
        cont = next((n for n in getattr(self, "flat", {}).get(h, ())
                     if n["role"] in ("tree", "list", "table", "document")
                     and n["rect"][0] + dx - 8 <= x0 and n["rect"][2] + dx + 60 >= x1
                     and n["rect"][3] > n["rect"][1]), None)
        if cont is None:
            return None
        return cont["rect"][1] + dy, cont["rect"][3] + dy

    def _wait_moved(self, place, old, still=0.65):
        """After a scroll: wait up to `still` s for place() to change from `old`, then until it has stayed the same for
        0.2 s (a page glides, and a busy browser publishes positions late), 1 s in all once it moves."""
        t0 = since = time.monotonic()
        last = old
        while True:
            time.sleep(0.03)
            t = time.monotonic()
            try:
                now = place()
            except Exception:  # a list can make the row again while it scrolls
                if t - t0 >= still:
                    return
                continue
            if old is None:  # it could not be read before the scroll: this is where it starts
                old = last = now
            if now != last:
                last, since = now, t
            elif t - since >= 0.2 and now != old:
                return
            if t - t0 >= (still if now == old else 1):
                return

    def _scroll_and_wait(self, scroll, place):
        """scroll() and wait until place() stops changing: 0.5 s when nothing moves, the fixed wait of the library."""
        try:
            old = place()
        except Exception:
            old = None
        done = scroll(waitTime=0)
        self._wait_moved(place, old, still=0.5)
        return done

    def _into_view(self, pattern, rec):
        def place():
            q = rec["el"].CurrentBoundingRectangle
            return q.left, q.top, q.right, q.bottom
        return self._scroll_and_wait(pattern.ScrollIntoView, place)

    def _scroll_if_clipped(self, rec, live, cy, force=False):
        """If an interactive element lies outside its visible viewport (e.g. scrolled off-screen in Ghost Mode
        or clipped in a virtualized tree/list), scroll it into view via UIA ScrollItemPattern on the header label
        (for container tree items whose rect spans descendants) or the element itself, falling back to ScrollPattern."""
        role = rec.get("role", "")
        if not force and role not in INTERACTIVE:
            return live
        vp = self._viewport_y(rec, live)

        def inside(y):
            if vp is None or vp[0] + 4 <= y <= vp[1] - 4:
                return True
            # a code editor (Power Apps formula bar) shows a 2 px strip on the very edge of its bar: no margin there.
            # Anything else that thin is what is left of a control scrolled out of view.
            top = live["rect"][1]
            return vp[0] < top and top + 14 <= vp[1] - 4 and self._thin_editor(rec, live)

        if not force and inside(cy):
            return live
        lbl = self._row_label(rec)
        targets = [t for t in (lbl, rec) if t is not None and t.get("el") is not None] or [rec]
        for tgt in targets:
            try:
                sip = common._get_pattern(self._ctl(tgt), "GetScrollItemPattern")
                if not sip:
                    continue
                el = tgt.get("el") or rec.get("el")

                def place():
                    if el is None:
                        return self._live(rec)["rect"]
                    q = el.CurrentBoundingRectangle
                    return q.left, q.top, q.right, q.bottom
                try:
                    old_t = place()
                except Exception:
                    old_t = None
                sip.ScrollIntoView(waitTime=0)
                self._wait_moved(place, old_t)
                live2 = self._live(rec)
                if live2:
                    live = live2
                    _, cy = self._row_center(rec, live)
                    if inside(cy):
                        return live
            except Exception:
                pass
        # Fallback: step ancestor ScrollPattern toward clipped element if ScrollIntoView was a no-op
        if not inside(cy):
            h = rec["hwnd"]
            ro, lo = rec.get("win_origin"), live.get("win_origin")
            dx = (lo[0] - ro[0]) if (ro and lo) else 0
            x0, _, x1, _ = live["rect"]
            sc = next((n for n in reversed(getattr(self, "flat", {}).get(h, ()))
                       if n.get("scrollable") and n["role"] != "document"
                       and n["rect"][0] + dx - 8 <= x0 and n["rect"][2] + dx + 60 >= x1), None)
            if sc is not None:
                try:
                    sp = common._get_pattern(self._ctl(sc), "GetScrollPattern")
                    if sp and getattr(sp, "VerticallyScrollable", False):
                        still = 0

                        def spot():  # a clipped rect can stay the same while its container does scroll
                            try:
                                at = sp.VerticalScrollPercent
                            except Exception:
                                at = None
                            return self._live(rec)["rect"], at
                        for _ in range(6):
                            amt = 1 if cy < vp[0] + 4 else 4  # SmallDecrement / SmallIncrement
                            try:
                                was = spot()
                            except Exception:  # the row is being made again: scroll all the same
                                was = None
                            sp.Scroll(2, amt, waitTime=0)
                            self._wait_moved(spot, was)
                            live2 = self._live(rec)
                            if not live2:
                                break
                            live = live2
                            _, cy = self._row_center(rec, live)
                            ended = was and was[1] is not None and (was[1] < 0.1 if amt == 1 else was[1] > 99.9)
                            still = still + 1 if ended and spot() == was else 0
                            if inside(cy) or still > 1:  # there, or the container is at its end
                                break
                except Exception:
                    pass
        return live

    def _is_covered_bg(self, h):
        """True when browser window `h` is actually hidden from the user (ghosted, minimized, or 100% occluded):
        keep tab actions inside `h` instead of detaching/reattaching a separate window that flashes over the user.
        Exposed side-monitor browsers (even if in `_awake_bg`) return False so their visible tab stays protected."""
        return (self._is_ghost(h)
                or bool(winapi._u32.IsIconic(h))
                or winapi._is_occluded(h, ghost=False))

    @staticmethod
    def _beside_user(h):
        """True when the user has another window of h's browser in front: all of them share one keyboard focus."""
        try:
            fg = winapi._u32.GetForegroundWindow()
            fg = (winapi._root_owner(fg) or fg) if fg else 0  # a bubble or dialog counts as its window
            return bool(fg and fg != h and parking._user_window(fg) and inputs._beside_front(h, fg)
                        and winapi._exe(winapi._pid(h)).lower() in browser.BROWSERS)
        except Exception:
            return False

    def _over_page(self, h, rect):
        """Is it in the browser's bars, above the page? The buttons of an alert or of a side panel are not."""
        page = max((n["rect"] for n in self.flat.get(h, ()) if n["role"] == "document" and not n.get("frame")),
                   key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), default=None)
        return page is None or page[3] <= page[1] or rect[3] <= page[1] + 8

    def _spare_user(self, i, rec, live, act, button="left"):
        """Do act(), a click on rec. With the user in another window of the same browser, that window loses the keys
        typed while a bubble of the browser opens (never open one) or a page loads (wait for a pause)."""
        h, name = rec["hwnd"], rec["name"].strip().lower()
        strip = rec["role"] == "tab item" and self._is_strip_tab(h, live["rect"][1])
        own = bool(rec.get("frame") and not rec.get("popup") and rec["role"] == "button")
        if not (own or strip or (rec["role"] == "hyperlink" and button != "right")) or not self._beside_user(h):
            return act()
        if (own and self._over_page(h, live["rect"]) and not any(name in names for names in _BTN.values())
                and name not in browser._CAPTION):
            raise inputs.UserInFront(
                f"id {i} {rec['name']!r} is a button of the browser itself, not of the page. It would open a bubble or a "
                "menu that takes the user's keystrokes: they have another window of the same browser in front. Nothing was "
                "done; it can be used once that window is not in front")

        def again():
            now = self._live(rec)
            why = stale_reason(rec, now)
            if not why and any(abs(a - b) > 4 for a, b in zip(now["rect"], live["rect"])):
                why = "moved"  # act() clicks where it was
            if why:
                raise common.StaleTarget(f"id {i} {why}; observe again")
        return inputs.in_user_pause(f"click {rec['name']!r}", act, again)

    # --- actions (REPL helpers) ---
    def click(self, id=None, name=None, role=None, button="left", double=False, real=False):
        """Act on an element in background via UIA patterns (Win32/WPF) or the agent's own virtual mouse cursor
        (Chromium/web — zero focus steal; real=True forces foreground + physical SendInput)."""
        self.stop()
        self.acted = True
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        self._risky_guard(rec)
        if (rec.get("frame") and rec["role"] == "button" and rec["name"].strip().lower() in _BTN["close"]
                and not self.confirmed and self._is_strip_tab(rec["hwnd"], live["rect"][1])):
            raise common.GuardBlocked(f"id {i} {rec['name']!r} is the browser's own button: it closes the tab or the whole window, "
                               "not something in the page. key('ctrl+w') closes the tab; run(..., confirm=True) if you "
                               "really mean this button")
        self._reset_wake(rec["hwnd"])
        x0, y0, x1, y1 = live["rect"]
        cx, cy = self._row_center(rec, live)
        ch_hwnd = inputs._child_target(rec["hwnd"], cx, cy)
        is_chrome = winapi._class_name(ch_hwnd).startswith("Chrome_WidgetWin_")
        if button == "left" and not double and not real and inputs.virtual and is_chrome:
            if rec["role"] == "tab item" and not rec.get("selected") and not self._is_covered_bg(rec["hwnd"]):
                if self._is_strip_tab(rec["hwnd"], y0) and self._spare_user(
                        i, rec, live, lambda: (inputs._look(), self.detach_tab(rec, live))[1]):
                    return
        has_rect = x1 > x0 and y1 > y0
        # On Chromium in background mode, UIA Invoke/Select/Expand/Toggle patterns activate Chrome_RenderWidgetHostHWND
        # and steal foreground; posted virtual clicks (vclick_at) have zero focus steal when the element has a rect.
        if button == "left" and not double and not real and not (inputs.virtual and is_chrome and has_rect):
            strip_tab = rec["role"] == "tab item" and self._is_strip_tab(rec["hwnd"], y0)
            if not (inputs.virtual and is_chrome and (strip_tab or rec["role"] in ("data item", "list item"))):
                ctl = self._ctl(rec)
                if rec.get("invoke"):
                    try:
                        p = common._get_pattern(ctl, "GetInvokePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            press = lambda: p.Invoke(waitTime=0)
                            if inputs.virtual and rec["role"] in ("button", "split button") and winapi._is_file_dialog(rec["hwnd"]):
                                winapi._press_dialog_button(rec["hwnd"], ctl.NativeWindowHandle, press, rec["name"], self.stop)
                            else:
                                press()
                            return
                    except common.DialogIgnored:
                        raise
                    except Exception:
                        pass
                if rec.get("legacy") and not is_chrome and rec["role"] in ("tab item", "hyperlink", "button", "menu item", "split button"):
                    try:
                        p = common._get_pattern(ctl, "GetLegacyIAccessiblePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.DoDefaultAction(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("toggle_ok") and rec["role"] in ("check box", "radio button"):
                    try:
                        p = common._get_pattern(ctl, "GetTogglePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.Toggle(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("sel_ok") and (rec["role"] in ("radio button", "tree item") or (not is_chrome and rec["role"] in ("tab item", "list item"))):
                    try:
                        p = common._get_pattern(ctl, "GetSelectionItemPattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.Select(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("expand_ok") and rec["role"] == "button":
                    try:
                        ep = common._get_pattern(ctl, "GetExpandCollapsePattern")
                        if ep:
                            inputs.notify_click(cx, cy, button)
                            if ep.ExpandCollapseState == 1:
                                ep.Collapse(waitTime=0)
                            else:
                                ep.Expand(waitTime=0)
                            return
                    except Exception:
                        pass
        why = stale_reason(rec, live, need_rect=not live.get("just_ghosted"))
        if why:
            raise common.StaleTarget(f"id {i} {why}; observe again")
        if inputs.virtual and not real:
            live = self._scroll_if_clipped(rec, live, cy)
            cx, cy = self._row_center(rec, live)
            if is_chrome and rec["role"] == "group":
                # Focusable search/input wrapper (e.g. Power Apps group "Buscar"): aim at inner edit if present
                # and re-arm WA_ACTIVE so keyboard focus cleanly leaves Monaco Formula Bar.
                inner = next((ch for ch in rec.get("children", ())
                              if ch["role"] == "edit" and ch["rect"][2] > ch["rect"][0] and ch["rect"][3] > ch["rect"][1]), None)
                if inner:
                    rr = rec.get("rect")
                    dx = (live["rect"][0] - rr[0]) if rr else 0
                    dy = (live["rect"][1] - rr[1]) if rr else 0
                    cx = (inner["rect"][0] + inner["rect"][2]) // 2 + dx
                    cy = (inner["rect"][1] + inner["rect"][3]) // 2 + dy
                if any(k in (rec.get("name") or "").lower() for k in ("buscar", "search", "filtrar", "filter")):
                    inputs.fake_active.discard(rec["hwnd"])
            if (is_chrome and rec["role"] == "edit" and button == "left" and not double
                    and 0 < live["rect"][3] - live["rect"][1] <= 8):
                # Code editors (Power Apps formula bar) expose a 2 px strip: a click on its centre misses the editor.
                self._require_focus(rec, live, rec["hwnd"], True)
                return
            pop, option = rec.get("popup"), False
            box = self._drop_list(rec) if not pop and is_chrome else None
            if box:
                # An option of an open <select> is read inside the page, but it lives in a window of its own: a click
                # sent to the page only closes the list.
                pop, area = winapi._list_window(rec["hwnd"], box["rect"])
                if pop and not (area[0] <= cx < area[2] and area[1] <= cy < area[3]):
                    raise common.StaleTarget(f"id {i} {_clip(rec['name'])!r} is further up or down in the open list: "
                                      "set_value(id of the list, option) finds it and picks it")
                option = bool(pop)
                if not pop and self._list_elsewhere(rec, box):
                    return
            self._spare_user(i, rec, live, lambda: inputs.vclick_at(
                cx, cy, button, 2 if double else 1, hwnd=pop if pop and winapi._u32.IsWindow(pop) else rec["hwnd"],
                **({"activate": False} if option else {})), button)
            return
        self._front(self._top_of(rec))
        inputs.click_at(cx, cy, button, 2 if double else 1, real=True)

    def dclick(self, id=None, **kw):
        self.click(id, double=True, **kw)

    def rclick(self, id=None, **kw):
        self.click(id, button="right", **kw)

    @staticmethod
    def _is_strip_tab(hwnd, y0):
        """True when a tab item sits in the browser's top tab strip (<90px from window top), not an in-page ARIA tab."""
        wr = ctypes.wintypes.RECT()
        return bool(winapi._u32.GetWindowRect(hwnd, ctypes.byref(wr)) and y0 - wr.top < 90)

    @classmethod
    def _focus_inside(cls, ctl, depth=3):
        """Does an element inside ctl have the keyboard focus (the text field of a combo box)?"""
        for c in ctl.GetChildren():
            if c.HasKeyboardFocus or (depth > 1 and cls._focus_inside(c, depth - 1)):
                return True
        return False

    def _wait_focus(self, rec, timeout=0.45):
        """Poll HasKeyboardFocus after a background click so Ctrl+A/C/V never races occluded Chromium/Monaco.
        True / False, or None when the element does not let us read it."""
        try:
            ctl = self._ctl(rec)
        except Exception:
            time.sleep(0.08)
            return None
        # a wrapper around the real field; give the click time to land, its inside may hold an older focus
        role, start = rec.get("role"), time.monotonic()
        inside_from = start + (0.0 if role == "combo box" else 0.1) if role in ("combo box", "group", "custom") else None
        end = start + timeout
        while time.monotonic() < end:
            try:
                if ctl.HasKeyboardFocus or (inside_from is not None and time.monotonic() >= inside_from
                                            and self._focus_inside(ctl)):
                    return True
            except Exception:
                return None
            time.sleep(0.03)
        return False

    def _quiet_point(self, rec, live):
        """Where a click on this element presses nothing that the last snapshot showed: the middle of what is in view of
        it, or a point around that, in a text field only when there is no other place; None when there is none."""
        lx0, ly0, lx1, ly1 = live["rect"]
        x0, y0 = (rec.get("rect") or live["rect"])[:2]
        dx, dy = lx0 - x0, ly0 - y0  # the page moved since the snapshot; a fixed panel over it did not

        def cut(a, b, lo, hi):  # (all of it when they do not meet: the snapshot is from before it moved there)
            return (max(a, lo), min(b, hi)) if max(a, lo) < min(b, hi) else (a, b)
        if rec.get("clip_y"):
            ly0, ly1 = cut(ly0, ly1, *self._viewport_y(rec, live))
        w = ctypes.wintypes.RECT()
        if winapi._frame_rect(rec["hwnd"], w):
            (lx0, lx1), (ly0, ly1) = cut(lx0, lx1, w.left, w.right), cut(ly0, ly1, w.top, w.bottom)
        near, fields = [], []
        for n in (rec, *_active_nodes(self.__dict__.get("flat", {}).get(rec["hwnd"], ()))):
            if n["role"] == "edit":
                fields.append(n["rect"])
            elif n["role"] != "document" and (
                    n["role"] in INTERACTIVE or any(n.get(k) for k in ("invoke", "toggle_ok", "sel_ok", "expand_ok"))):
                near.append(n["rect"])

        def free(x, y, taken):
            return not any(a <= u < c and b <= v < e for a, b, c, e in taken for u, v in ((x, y), (x - dx, y - dy)))
        parts = (0.5, 0.25, 0.75, 0.1, 0.9, 0.02, 0.98)
        spots = sorted(((px, py) for px in parts for py in parts), key=lambda p: abs(p[0] - 0.5) + abs(p[1] - 0.5))
        spots = [(lx0 + int((lx1 - lx0) * px), ly0 + int((ly1 - ly0) * py)) for px, py in spots]
        return next((p for taken in (near + fields, near) for p in spots if free(*p, taken)), None)

    def _free_x(self, rec, live, y):
        """Where to click at height y, just below this thin field, without pressing another control that the last
        snapshot showed there: its middle, or a point to the sides; None when all are taken. An element that holds
        the whole field is its wrapper, not a neighbour."""
        lx0, ly0, lx1, _ = live["rect"]
        x0, y0, x1, y1 = rec.get("rect") or live["rect"]
        ys, dx = {y, y - (ly0 - y0)}, lx0 - x0  # the page moved since the snapshot; a fixed panel over it did not
        near = []
        for n in self.__dict__.get("flat", {}).get(rec["hwnd"], ()):
            a, b, c, e = n["rect"]
            acts = (n["role"] in INTERACTIVE and n["role"] != "document" or n["role"] in ("image", "custom")
                    or any(n.get(k) for k in ("invoke", "toggle_ok", "sel_ok", "expand_ok")))
            wraps = a <= x0 and b <= y0 and c >= x1 and e >= y1
            if acts and not wraps and any(b <= v < e for v in ys):
                near.append((a, c))
        for part in (2, 4, 1.34, 8, 1.15):
            x = lx0 + int((lx1 - lx0) / part)
            if not any(a <= v < c for a, c in near for v in (x, x - dx)):
                return x
        return None

    def _thin_editor(self, rec, live):
        """The input of a code editor (Monaco's class names), a strip both now and in the last snapshot, off the edges
        of its viewport: not what is left in view of a taller field."""
        r, now, clip = rec.get("rect"), live["rect"], rec.get("clip_y")
        if not (rec.get("role") == "edit" and r and clip and r[3] - r[1] <= 4 and now[3] - now[1] <= 4
                and clip[0] < r[1] and r[3] < clip[1]):
            return False
        try:
            return bool({"inputarea", "native-edit-context"} & set((self._ctl(rec).ClassName or "").split()))
        except Exception:
            return False

    def _room_below(self, rec, live, below):
        """Every container of a strip, as it is now, holds its top and `below` px more. The snapshot leaves unnamed
        containers out, and one of them can cut the editor off."""
        top = live["rect"][1]
        vp = self._viewport_y(rec, live)
        if vp is None or not (vp[0] < top and top + below <= vp[1] - 4):
            return False
        try:
            box = self._ctl(rec)
            for _ in range(60):
                box = box.GetParentControl()
                if box is None:
                    return True
                b = box.BoundingRectangle
                if b.bottom > b.top and (b.top > top or top + below >= b.bottom):
                    return False
                if box.NativeWindowHandle == rec["hwnd"]:
                    return True  # above it is the desktop, which UIA sizes as the primary monitor only
        except Exception:
            pass
        return False

    def _still_focused(self, rec):
        """Focus read once more after a pause: the read right after an action can still be the old one."""
        time.sleep(0.10)
        try:
            return bool(self._ctl(rec).HasKeyboardFocus)
        except Exception:
            return False

    def _focus_edit(self, rec, live, h, click=False):
        """Focus a Chromium edit/Monaco/Lexical field in background: auto-scrolls clipped edits into view first;
        if an occluded renderer or sticky footer blocks the first click, scrolls via ScrollIntoView + flushes
        visibility via _pulse_wake + re-arms WM_ACTIVATE(WA_ACTIVE) and retries, then settles before chords.
        click: the caller wants the click itself, not only the focus."""
        was_focused = False
        try:
            was_focused = bool(self._ctl(rec).HasKeyboardFocus)
        except Exception:
            pass
        x0, y0, x1, y1 = live["rect"]
        live = self._scroll_if_clipped(rec, live, (y0 + y1) // 2)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        seen, confirm = rec.get("rect") or live["rect"], False
        if was_focused and rec.get("role") == "edit" and y1 - y0 <= 4 and seen[3] - seen[1] <= 4 and x1 - x0 >= 40:
            # A code editor (Power Apps formula bar) shows a 2 px strip on the edge of its bar: a click on the strip
            # moves the focus to the box beside it, and the focus read next is still the old one. Click its text.
            # Without the focus it may be a plain field almost out of view, with a button below: its centre is clicked.
            confirm, x = True, self._free_x(rec, live, y0 + 14)
            if x is not None and (click or x == cx):
                cx, cy = x, y0 + 14
            elif self._still_focused(rec):  # the read above can be older than the last action
                if click:
                    raise common.FocusFailed(f"{rec.get('role')} {_clip(rec.get('name') or '')!r} already has the keyboard, but "
                                      "other controls cover the place to click: nothing was clicked. type(), key() and "
                                      "set_value() work in it as it is")
                return True  # keys wake the page themselves: no click, so nothing is pressed and the cursor stays
        elif x1 - x0 >= 40 and self._thin_editor(rec, live) and self._room_below(rec, live, 14):
            # The same strip without the focus. A field almost out of view touches the edge of what cuts it off; this
            # one does not, so it really is that thin: a click on it misses the editor.
            x = self._free_x(rec, live, y0 + 14)
            if x is not None:
                cx, cy = x, y0 + 14
        inputs.vclick_at(cx, cy, hwnd=h)
        if self._wait_focus(rec) and (not confirm or self._still_focused(rec)):
            time.sleep(0.03 if was_focused else 0.10)  # let heavy Monaco/Power Fx editors mount keybindings on focus
            return True
        # First click missed (e.g. sticky footer covered the edit or occluded renderer dropped it):
        # scroll into view explicitly and wake if occluded before retrying.
        live = self._scroll_if_clipped(rec, live, cy, force=True)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if winapi._class_name(h) == "Chrome_WidgetWin_1" and winapi._is_occluded(h, ghost=h in self.__dict__.get("ghosts", ())):
            self._pulse_wake(h)
        inputs.fake_active.discard(h)  # re-arm WM_ACTIVATE(WA_ACTIVE) if focus raced tab switch or WA_INACTIVE
        time.sleep(0.06)
        clip_y = rec.get("clip_y")
        ro, lo = rec.get("win_origin"), live.get("win_origin")
        dy = (lo[1] - ro[1]) if (ro and lo) else 0
        near_bottom = bool(clip_y and y1 >= clip_y[1] + dy - 120 and y1 - y0 > 24)
        retry_y = y0 + 10 if near_bottom else cy
        if y1 - y0 <= 8:
            x = self._free_x(rec, live, y0 + 14)
            if x is not None:
                cx, retry_y = x, y0 + 14
        inputs.vclick_at(cx, retry_y, hwnd=h)
        got = self._wait_focus(rec, timeout=0.4)
        if got and confirm:
            return self._still_focused(rec)
        if got:
            time.sleep(0.10)
            return True
        return got

    def _require_focus(self, rec, live, h, click=False):
        """_focus_edit, but raise when the field is known not to have the keyboard: Ctrl+A / Backspace / text would
        go to whatever does have it (the whole page, the selected control of a designer...)."""
        # a busy page gives the focus late: look a little longer before giving up, without another click
        if self._focus_edit(rec, live, h, click) is False and not (
                self._wait_focus(rec, timeout=1.2) and self._still_focused(rec)):
            raise common.FocusFailed(f"could not put the cursor in {rec.get('role')} {_clip(rec.get('name') or '')!r}: nothing "
                              "was typed. Something may cover it: observe() or show(), then try again")

    def _read_value(self, rec):
        """Live text of a field through ValuePattern (dots for a password); None when it cannot be read."""
        try:
            p = self._ctl(rec).GetValuePattern()
            v = p.Value if p else None
            return v if isinstance(v, str) else None
        except Exception:
            return None

    def _is_secret(self, rec):
        try:
            return getattr(self._ctl(rec), "IsPassword", False) is True
        except Exception:
            return False

    def _settled(self, rec, text, before=None):
        """Wait for the page to show what was written -> (field_holds verdict, text seen). Waits longer while the
        field still shows its old value: a busy page is slow to report, not necessarily wrong."""
        t0 = time.monotonic()
        secret = self._is_secret(rec)
        while True:
            got = self._read_value(rec)
            if got is None:
                return None, None
            ok = len(got) == len(text) if secret else field_holds(got, text)  # a password only shows its length
            if ok is False and not secret and (completed(got, text, before) or reformatted(got, text, before)):
                ok = True
            if secret and not ok and time.monotonic() - t0 > 3.0:
                raise RuntimeError(f"the password field shows {len(got)} characters instead of {len(text)}")
            if ok or time.monotonic() - t0 > (3.0 if got == before else 1.2):
                return ok, got
            self.stop()
            time.sleep(0.05)

    def _clear_field(self, rec, h, is_chr=True):
        """Ctrl+A and Backspace, checked. A busy page or another window can swallow the Ctrl+A: writing then added the
        new text to the old one (two formulas mixed). Raises, with nothing written, when the old text will not go."""
        old = self._read_value(rec) if is_chr and rec is not None else None
        now = old
        for attempt in range(3):
            if attempt:
                inputs.fake_active.discard(h)
                self._require_focus(rec, self._live(rec) or rec, h)
            inputs.vkey("ctrl+a", hwnd=h)
            time.sleep((0.10 + 0.3 * attempt) if is_chr else 0.02)
            inputs.vkey("backspace", hwnd=h)
            time.sleep(0.06 if is_chr else 0.03)
            if not old or not _squash(old):
                return
            end = time.monotonic() + 0.4 + 0.6 * attempt
            while True:
                now = self._read_value(rec)
                if now is None or not _squash(now):
                    return
                if time.monotonic() >= end:
                    break
                self.stop()
                time.sleep(0.04)
        # a mask or a default value may stay ("0", "$"); most of the old text must not
        if re.search(r"[^\W0]", now) and len(now) >= len(old) - 3 and (now in old or old in now):
            raise RuntimeError(f"could not delete the old text of {rec.get('role')} {_clip(rec.get('name') or '')!r}: "
                               "the new one was not written, and the old one may have lost its last characters. The page "
                               "is busy or the field is read-only: check it and try again")

    def _holds_all(self, h, text):
        """Compare the whole text of the focused editor (the accessible value stops at 500 characters: old text left
        below went unseen). True / False / None when it does not let us copy. Leaves the cursor at the end."""
        want, seen = _squash(text), None
        for wait in (0.10, 0.4, 0.9):  # a busy editor selects late: copying too early only gives one line
            got = self.copy(hwnd=h, _wait=wait)
            if got:
                seen = _squash(got) == want
                if seen:
                    break
        inputs.vkey("ctrl+end", hwnd=h)  # never leave everything selected: the next key would replace it
        return seen

    def _steady_front(self, quiet=0.4, timeout=2.5):
        """Wait until the same window has been in front for `quiet` seconds."""
        fg, since, end = winapi._u32.GetForegroundWindow(), time.monotonic(), time.monotonic() + timeout
        while time.monotonic() < end:
            self.stop()
            time.sleep(0.03)
            now = winapi._u32.GetForegroundWindow()
            if now != fg:
                fg, since = now, time.monotonic()
            elif time.monotonic() - since >= quiet:
                return True
        return False

    def _write_checked(self, rec, h, text, write):
        """Replace a field's text and read it back: on a mismatch write again, then raise. Never leaves a mix of the
        old and the new text without telling. Keys get lost while windows are fighting for the foreground (one is
        opening, the user is switching), so the second try waits for that to settle and there is a third one."""
        before = self._read_value(rec)
        got, below = None, ""
        for attempt in range(3):
            if attempt:
                self._steady_front()
                inputs.fake_active.discard(h)
                self._require_focus(rec, self._live(rec) or rec, h)
            write()
            ok, got = self._settled(rec, text, before)
            if ok is not False and text and ("\n" in text or len(text) >= UIA_VALUE_CAP):
                if self._holds_all(h, text) is False:
                    ok, below = False, " (and other text further down)"
            if ok is not False:
                return
        raise RuntimeError(f"{rec.get('role')} {_clip(rec.get('name') or '')!r} holds {_clip(got or '')!r}{below} instead of "
                           f"{_clip(text)!r} after 3 tries. The page may reformat what is typed: check the field "
                           "before saving")

    def copy(self, id=None, name=None, role=None, hwnd=None, _wait=0.05):
        """Read full text from a code editor, long field, or browser document (where UIA caps ValuePattern at
        500 chars or stores only the URL on document nodes) via background Ctrl+A + Ctrl+C, preserving all
        clipboard formats."""
        self.stop()
        before = self.__dict__.get("_acted_at")
        self.acted = True
        self.__dict__.update(_acted_at=before, _acted_before=before)  # reading: the next step does not wait for it
        h, rec, live = hwnd, None, None
        already = False
        is_doc = False
        if id is not None or name is not None or role is not None:
            self.__dict__["_reading"] = True  # a name that is not there does not use up the next action's wait
            rec, live = self._checked(self._id(id, name, role))
            h = rec["hwnd"]
            is_doc = rec.get("role") == "document"
            self._reset_wake(h)
            try:
                ctl = self._ctl(rec)
                role_r = rec.get("role")
                if role_r == "text" and rec.get("el_name") is not None:
                    return rec["name"]  # several texts shown as one line: its element only holds the first
                if role_r in ("text", "document"):
                    # Direct UIA TextPattern (or full Name on text nodes): instant (<2ms), zero clipboard
                    # touch, works in background even when Omnibox keeps focus or text extends past viewport.
                    tp = common._get_pattern(ctl, "GetTextPattern")
                    if tp is not None:
                        try:
                            txt = tp.DocumentRange.GetText(-1)
                            if isinstance(txt, str):
                                cleaned = txt.replace("\ufffc", "")
                                if cleaned.strip():
                                    return cleaned
                        except Exception:
                            pass
                    if role_r == "text":
                        nm = getattr(ctl, "Name", None)
                        if isinstance(nm, str) and nm.strip():
                            return nm
                eh = ctl.NativeWindowHandle if inputs.virtual else 0
                if eh and winapi._class_name(eh) in ("Edit", "RichEdit20W", "RichEdit20A", "RICHEDIT50W", "RichEditD2DPT"):
                    # Direct Win32/RichEdit read: <2ms, locale-independent (never trips Spanish Ctrl+A=Abrir), zero clipboard touch
                    n = ctypes.c_size_t(0)
                    if inputs._u32.SendMessageTimeoutW(eh, 0x000E, 0, 0, 0x0002, 500, ctypes.byref(n)):
                        if n.value == 0:
                            return ""
                        buf = ctypes.create_unicode_buffer(n.value + 2)
                        res = ctypes.c_size_t(0)
                        if inputs._u32.SendMessageTimeoutW(eh, 0x000D, n.value + 1, ctypes.addressof(buf), 0x0002, 500, ctypes.byref(res)):
                            return buf.value
                already = bool(ctl.HasKeyboardFocus)
            except Exception:
                pass
        elif not h:
            self._target_there()
            h = self.resolve().NativeWindowHandle
        else:
            self.lock_window(h)

        def _focus_target():
            if not rec or not live:
                return
            x0, y0, x1, y1 = live["rect"]
            rw = ctypes.wintypes.RECT()
            if winapi._u32.GetWindowRect(h, ctypes.byref(rw)) and rw.right > rw.left and rw.bottom > rw.top:
                cx0, cx1 = max(x0, rw.left + 8), min(x1, rw.right - 8)
                cy0, cy1 = max(y0, rw.top + 8), min(y1, rw.bottom - 8)
                if cx1 > cx0 and cy1 > cy0:
                    x0, y0, x1, y1 = cx0, cy0, cx1, cy1
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            if inputs.virtual:
                if is_doc:
                    # Click the safe top-left viewport gutter so we focus the document & dismiss any Translate/info
                    # popup without triggering centered page links/buttons.
                    px = x0 + 6 if (x1 - x0) > 20 else cx
                    py = y0 + 6 if (y1 - y0) > 20 else cy
                    inputs.vclick_at(px, py, hwnd=h)
                    time.sleep(0.10)
                elif rec.get("role") in ("edit", "combo box"):
                    self._require_focus(rec, {**live, "rect": (x0, y0, x1, y1)}, h)
                else:
                    self._focus_edit(rec, {**live, "rect": (x0, y0, x1, y1)}, h)
            else:
                self._front(self._top_of(rec))
                px = (x0 + 6 if (x1 - x0) > 20 else cx) if is_doc else cx
                py = (y0 + 6 if (y1 - y0) > 20 else cy) if is_doc else cy
                inputs.click_at(px, py, real=True)
                time.sleep(0.06)

        if rec is not None and not already:
            _focus_target()
        with clipboard._clip_lock(stop=self.stop):
            prev = clipboard._clip_save()
            sentinel = f"__WINHANDS_COPY_{time.monotonic_ns()}__"
            ours = {sentinel}  # any other text found at the end was copied by the user
            shown, used, unsure = None, False, None  # unsure: (text, snapshot) that may be the user's copy or the page's late answer
            min_len = 0 if is_doc else (len((rec.get("value") or "").rstrip("…").strip()) if rec else 0)
            doc_url = (rec.get("value") or "").strip() if (is_doc and rec) else ""
            bare_url = re.sub(r"^https?://", "", doc_url, flags=re.I).rstrip("/") if doc_url else ""

            def _is_own_url(s):
                if not doc_url or not s:
                    return False
                t = s.strip()
                if t == doc_url:
                    return True
                return bool(bare_url) and re.sub(r"^https?://", "", t, flags=re.I).rstrip("/") == bare_url

            def _grab_once(wait=_wait, tries=2):
                nonlocal prev, used, unsure
                if used:
                    new = clipboard._clip_keep(prev, ours, h)
                    if new is not prev and clipboard._clip_same_app(h):
                        unsure = (clipboard._clip_get(), new)
                    else:
                        prev = new
                used = True
                clipboard._clip_set_transient(sentinel)
                if inputs.virtual:
                    inputs.vkey("ctrl+a", hwnd=h)
                    time.sleep(wait)
                    inputs.vkey("ctrl+c", hwnd=h)
                else:
                    inputs.press("ctrl+a")
                    time.sleep(0.05)
                    inputs.press("ctrl+c")
                end = time.monotonic() + 0.55
                while time.monotonic() < end:
                    time.sleep(0.04)
                    got = clipboard._clip_get()
                    if got is not None and got != sentinel:
                        if inputs.virtual and clipboard._clip_by_user(h):  # their Ctrl+C, not the answer of the page
                            return _grab_once(wait, tries - 1) if tries > 1 else None
                        ours.add(got)
                        return got
                return None

            try:
                got = _grab_once()
                if is_doc and _is_own_url(got):
                    # Omnibox kept focus after address-bar navigation and Ctrl+A/C copied the URL instead of the page.
                    got = None
                if got is None and rec is not None and (already or is_doc):
                    # Cold focus or browser popup (e.g. Translate bubble / Omnibox) swallowed Ctrl+A/C:
                    # re-arm WA_ACTIVE, explicitly click into the document/field, and retry once.
                    inputs.fake_active.discard(h)
                    _focus_target()
                    got = _grab_once()
                    if is_doc and _is_own_url(got):
                        got = None
                if got is not None and min_len and len(got.strip()) < min_len:
                    # Monaco copies only the current line when Ctrl+A races cold focus; settle once and retry.
                    time.sleep(0.15)
                    got2 = _grab_once()
                    if got2 is not None and len(got2) > len(got):
                        got = got2
                is_field = rec is not None and rec.get("role") in ("edit", "combo box")
                shown = self._read_value(rec) if is_field else None
                for wait in (0.4, 0.9):  # a busy editor had not selected everything yet: only one line was copied
                    if got is None or not shown or shows_part_of(shown, got):
                        break
                    inputs.fake_active.discard(h)
                    _focus_target()
                    got = _grab_once(wait) or got
                    shown = self._read_value(rec)
                if got is not None:
                    if shown and not shows_part_of(shown, got):
                        if inputs.virtual and self._beside_user(h) and inputs.user_idle() < 2:
                            ours.discard(got)  # the user is in another window of this browser: it may be their copy
                        raise RuntimeError(f"copy read text that is not in {rec['role']} {_clip(rec.get('name') or '')!r} "
                                           f"(it shows {_clip(shown)!r}): click the field and try again")
                    return got
                part = (shown or rec.get("value") or "") if is_field else ""
                if len(part) >= UIA_VALUE_CAP or "\n" in part.strip() or "\u2026" in part:
                    # a code editor only shows the lines around the cursor: never pass them off as the whole text
                    raise RuntimeError("copy got no answer from the page, and its accessible value may be only a part "
                                       "of the text: try again")
                return "" if is_doc else (shown or rec.get("value", "")) if rec else ""
            finally:
                try:
                    seen = [t for t in ours if t != sentinel]
                    known = seen or ([shown] if shown and inputs.user_idle() < 3 else [])
                    if unsure and (unsure[0] is None or known and not any(
                            unsure[0] in t or shows_part_of(t, unsure[0]) for t in known)):
                        prev = unsure[1]  # an image or files, or not a text of the page: the user copied it
                    clipboard._clip_give_back(prev, ours, h)
                except Exception:
                    pass

    def paste(self, text, id=None, name=None, role=None, replace=False, hwnd=None, _retry_rec=None):
        """Paste exact text (ideal for multi-line formulas / Monaco editors) via Ctrl+V in background without
        stealing focus, saving and restoring all clipboard formats."""
        self.stop()
        self.acted = True
        h, rec, live = hwnd, None, None
        if id is not None or name is not None or role is not None:
            rec, live = self._checked(self._id(id, name, role))
            h = rec["hwnd"]
            x0, y0, x1, y1 = live["rect"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            if inputs.virtual:
                if winapi._class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_"):
                    self._require_focus(rec, live, h)
                    if replace:
                        self._write_checked(rec, h, text, lambda: self.paste(text, hwnd=h, replace=True,
                                                                             _retry_rec=(rec, live)))
                        return
                else:
                    inputs.vclick_at(cx, cy, hwnd=h)
                    time.sleep(0.04)
            else:
                self._front(self._top_of(rec))
                inputs.click_at(cx, cy, real=True)
                time.sleep(0.04)
        elif not h:
            self._target_there()
            h = self.resolve().NativeWindowHandle
        else:
            self.lock_window(h)
        if rec is None and _retry_rec is not None:
            rec, live = _retry_rec
        self._reset_wake(h)
        is_chr = winapi._class_name(h).startswith("Chrome_WidgetWin_") if inputs.virtual else False
        with clipboard._clip_lock(stop=self.stop):
            prev = clipboard._clip_save()
            tpid = winapi._pid(h) if h else 0

            def _make_offer():
                try:
                    return clipboard._clip_offer(text, target_pid=tpid)
                except TypeError:
                    return clipboard._clip_offer(text)

            try:
                read = _make_offer()
                if read is None:
                    clipboard._clip_set_transient(text)
                if replace:  # only once the text is on the clipboard: a busy one must not empty the field
                    if inputs.virtual:
                        self._clear_field(rec, h, is_chr)
                    else:
                        inputs.press("ctrl+a")
                        inputs.press("backspace")
                if inputs.virtual:
                    inputs.vkey("ctrl+v", hwnd=h)
                else:
                    inputs.press("ctrl+v")
                sent = time.monotonic()
                got_read = False
                if read is not None:
                    # keep the text on the clipboard until the app really read it (a background page can take
                    # seconds); restoring earlier makes it paste the user's old clipboard. If the first Ctrl+V
                    # goes unread (cold Monaco focus or dropped WA_ACTIVE), re-arm WA_ACTIVE, re-focus, and retry once.
                    # Without replace there is no second one: a first Ctrl+V that was only late would paste twice.
                    can_retry = replace and inputs.virtual and (rec is not None or is_chr)
                    first_budget = min(1.2, clipboard.PASTE_READ_TIMEOUT) if can_retry else (
                        clipboard.PASTE_READ_TIMEOUT if replace or not is_chr else max(clipboard.PASTE_READ_TIMEOUT, 8.0))
                    end1 = sent + first_budget
                    while True:
                        if read.wait(0.05):
                            got_read = True
                            break
                        if time.monotonic() >= end1:
                            break
                        self.stop()
                    if not got_read and can_retry:
                        inputs.fake_active.discard(h)
                        if rec is not None and live is not None:
                            x0, y0, x1, y1 = live["rect"]
                            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
                            if is_chr or winapi._class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_"):
                                self._require_focus(rec, live, h)
                            else:
                                inputs.vclick_at(cx, cy, hwnd=h)
                                time.sleep(0.04)
                        prev = clipboard._clip_keep(prev, {str(text)}, h)
                        read2 = read = _make_offer()
                        if read2 is None:  # nobody tells when it is read: like a first paste without an offer
                            clipboard._clip_set_transient(text)
                        if replace:  # after the offer, as above
                            self._clear_field(rec, h, is_chr)
                        inputs.vkey("ctrl+v", hwnd=h)
                        sent = time.monotonic()
                        if read2 is not None:
                            end2 = sent + clipboard.PASTE_READ_TIMEOUT
                            while True:
                                if read.wait(0.05):
                                    got_read = True
                                    break
                                if time.monotonic() >= end2:
                                    break
                                self.stop()
                if read is not None and not got_read:
                    # Both Ctrl+V offers expired unread: never fail silently!
                    if (rec is not None and rec.get("settable")
                            and (replace or not str(rec.get("value") or "").strip())
                            and "\n" not in text and len(text) <= 500):
                        self._set_text(rec, text)
                        return
                    raise RuntimeError("paste timed out: target window did not read clipboard. It may be busy: check the "
                                       "field before pasting again")
                # never less than 0.12 s after Ctrl+V (or 0.75 s if a foreign clipboard monitor consumed the offer)
                floor = 0.75 if getattr(read, "foreign_read", False) else 0.12
                time.sleep(max(0.03, floor - (time.monotonic() - sent)))
            finally:
                try:
                    clipboard._clip_give_back(prev, {str(text)}, h)
                except Exception:
                    pass

    _is_address_bar = staticmethod(is_address_bar)

    def _bar_holds(self, rec, want, h, timeout=0.8):
        """Wait for the address bar to show exactly `want` -> (True / False / None when it cannot be read, text shown).
        The browser's own completion (selected after what was typed) is deleted: Enter would open that address."""
        goal, deleted = _bare_url(want), False
        end = time.monotonic() + timeout
        while True:
            shown = self._read_value(rec)
            if shown is None:
                return None, ""
            got = _bare_url(shown)
            if got == goal:
                return True, shown
            if len(shown) >= UIA_VALUE_CAP and goal.startswith(got):
                return None, shown  # the value itself is cut
            if got.startswith(goal) and not deleted:
                inputs.vkey("delete", hwnd=h)
                deleted = True
            elif time.monotonic() >= end:
                return False, shown
            self.stop()
            time.sleep(0.05)

    def _type_into_empty(self, rec, text, h):
        """Letters into an empty field, the last one apart -> True when the field showed the others. A page may submit a
        code with its last character and empty the field: afterwards that looks the same as a text that never arrived."""
        inputs.vtext(text[:-1], hwnd=h)
        want = "".join(c for c in text[:-1] if c.isalnum()).casefold()
        shows = lambda: want in "".join(c for c in self._read_value(rec) or "" if c.isalnum()).casefold()
        seen = bool(want) and self._until(shows, 0.3)
        inputs.vtext(text[-1], hwnd=h)
        return seen

    def _check_typed(self, rec, text, before, enter, seen=False):
        """type() adds text to a field: raise when the value did not change, or stays empty, or holds only the start of the text. No
        second try (it could write twice). A page may write it its own way (3/5/2026 -> 03/05/2026) or take it out of
        the field (tags). The tiny field where a terminal or code editor catches the keys never shows a value.
        seen: the field held the text before its last character. -> True when the page took it and emptied the field."""
        x0, y0, x1, y1 = rec["rect"]
        tiny = x1 - x0 < 40 or y1 - y0 < 12
        if rec.get("role") == "document":
            return  # its value is the address of the page, not its text
        plain = lambda t: "".join(c for c in t if c.isalnum()).casefold()
        want, end = plain(text), time.monotonic() + 1.2
        while want:
            got = self._read_value(rec)
            if got is None or (tiny and not got and not before):
                return
            if seen and not got and text.rstrip(" ")[-1:] not in (",", ";"):  # (a separator makes a tag: not sent yet)
                time.sleep(0.15)  # not just blank for a moment while the page draws it again
                got = self._read_value(rec) or ""
                if not got:
                    return True
            now = plain(got)
            if (want in now and (got != before or now == want)) or len(got) >= UIA_VALUE_CAP or "\u2026" in got:
                return  # (a long value is cut: the text may be in the part that is not shown)
            if got != before:
                rest = iter(now)
                if all(c in rest for c in want):
                    return  # all there, in order, with characters the page added
            if time.monotonic() >= end:
                if not got and text.rstrip(" ")[-1:] in (",", ";"):
                    return  # a separator: the page made a tag of it and emptied the field
                if got and got != before and not self._has_focus(rec):
                    return  # one box of several (a code): the page moved on to the next ones
                if "\n" in text and (got or before):
                    return  # code editors show only some of the lines: cannot tell
                if got != before:
                    old = plain(before)
                    new = now[len(old):] if now.startswith(old) else now
                    left = want[len(new):] if new and want.startswith(new) else ""
                    # 260.00 -> 260 is a format; 260 -> 26 or half a word is a text that was cut
                    if not left or not (text.strip().isalnum() or any(c.isalpha() for c in left)):
                        return
                raise RuntimeError(f"{_clip(text)!r} was not written in {rec.get('role')} {_clip(rec.get('name') or '')!r}: "
                                   f"it shows {_clip(got)!r}." + (" Enter was not pressed." if enter else "")
                                   + (" Use set_value(id, text) to replace the whole text" if got else
                                      " The page may have taken it and emptied the field: look before you write it again"))
            self.stop()
            time.sleep(0.05)

    def _has_focus(self, rec):
        try:
            return bool(self._ctl(rec).HasKeyboardFocus)
        except Exception:
            return True

    def _inner_edit(self, i, rec):
        """Id of the text field inside a combo box of a page (a search with a list), where the text goes; else i."""
        if rec.get("role") != "combo box" or not winapi._class_name(rec["hwnd"]).startswith("Chrome_WidgetWin_"):
            return i
        reg, flat = self.__dict__.get("reg"), self.__dict__.get("flat", {}).get(rec["hwnd"], ())
        box = next((n for n in flat if n["role"] == "combo box" and reg.id_of(n) == i), None)
        edit = next((n for n in all_nodes(box) if n["role"] == "edit"), None) if box else None
        return reg.id_of(edit) if edit else i

    @staticmethod
    def _state_now(rec, prop, key):
        """A yes/no property read live; what the last snapshot said when it cannot be read."""
        try:
            return bool(getattr(rec["el"], prop))
        except Exception:
            return rec.get(key)

    def info(self, id=None, name=None, role=None):
        """One element read live and whole -> dict(id, role, name, value, rect, enabled, focused). observe() and find()
        cut long names and values."""
        self.__dict__.update(_reading=True, _acted_before=self.__dict__.get("_acted_at"))  # reading is no action
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        try:
            full = self._ctl(rec).Name
        except Exception:
            full = None
        return {"id": i, "role": rec.get("role"), "name": full or rec.get("name") or "", "value": self._read_value(rec),
                "rect": tuple(live["rect"]), "enabled": self._state_now(rec, "CurrentIsEnabled", "enabled"),
                "focused": self._state_now(rec, "CurrentHasKeyboardFocus", "focused")}

    def _drop_list(self, rec):
        """The drop-down list (combo box) that holds this option, else None."""
        if rec.get("role") != "list item":
            return None
        i = self.reg.id_of(rec)
        return next((c for c in self.__dict__.get("flat", {}).get(rec["hwnd"], ()) if c["role"] == "combo box"
                     and any(n["role"] == "list item" and self.reg.id_of(n) == i for n in all_nodes(c))), None)

    def _is_drop_down(self, rec):
        """A combo box to pick from, with no text to write (a <select>), of a Chromium page."""
        if rec.get("role") != "combo box":
            return False
        try:
            return self._ctl(rec).GetPattern(10014) is None  # TextPattern
        except Exception:
            return False

    def _expanded(self, rec):
        try:
            return self._ctl(rec).GetExpandCollapsePattern().ExpandCollapseState == 1
        except Exception:
            return False

    def _own_options(self, ctl, depth=4):
        """The options of an open <select>, also those further down than its window shows."""
        out = []
        for c in ctl.GetChildren():
            if c.ControlTypeName == "ListItemControl":
                out.append(c)
            elif depth:
                out += self._own_options(c, depth - 1)
        return out

    def _close_list(self, rec):
        """Escape, only while the list is open: in a closed one it would close the dialog around it. The page does not
        hear it is active first: that closes the list, and the key would then change the value."""
        if self._expanded(rec):
            inputs.vkey("escape", hwnd=rec["hwnd"], activate=False)

    def _list_elsewhere(self, rec, box):
        """The open list of `box` is not under it (its window is off-screen, or too near an edge of the monitor), and a
        click on the page would only close it: pick the option with the keys. False when no list has a window open."""
        r, wide = ctypes.wintypes.RECT(), box["rect"][2] - box["rect"][0] - 12
        # the window of a list has no title and never takes the focus (WS_EX_NOACTIVATE); a bubble of the browser over a
        # list that the page draws has a title and takes it (measured)
        if not any(winapi._u32.IsWindowVisible(p) and winapi._popup_owner(p) and winapi._u32.GetWindowLongW(p, -20) & 0x08000000
                   and not winapi._title(p) and winapi._u32.GetWindowRect(p, ctypes.byref(r))
                   and r.right - r.left >= wide for p in winapi._owned(rec["hwnd"])):
            return False
        box = {**box, "hwnd": rec["hwnd"]}  # a node of the tree does not say its window
        own = self._own_options(self._ctl(box))
        hits = [c for c in own if c.Name == rec.get("el_name", rec["name"]) and c.IsEnabled]
        if len(hits) != 1:
            raise common.StaleTarget(f"{_clip(rec['name'])!r} could not be told in the open list, and nothing was picked: "
                              "set_value(id of the list, option)")
        self._pick_with_keys(box, own, hits[0])
        return True

    def _pick_with_keys(self, rec, own, hit):
        """Arrows and Enter inside an open <select>. A click only reaches the options in sight (those of a scrolled
        list are read at the wrong place), and UIA's Select waits 2 s and brings the window to the front (measured)."""
        h, usable = rec["hwnd"], [c for c in own if c.IsEnabled]  # the arrows skip the disabled ones
        at = next((k for k, c in enumerate(usable) if c.GetSelectionItemPattern().IsSelected), None)
        steps = usable.index(hit) - (at or 0)
        if not self._expanded(rec):
            raise RuntimeError(f"the list {_clip(rec.get('name') or '')!r} closed before picking: nothing was changed, "
                               "try again")
        if at is None:
            inputs.vkey("home", hwnd=h, activate=False)
        if steps:
            inputs.vkey("down" if steps > 0 else "up", times=abs(steps), hwnd=h, activate=False)
        inputs.vkey("enter", hwnd=h, activate=False)

    def _choose(self, i, rec, value):
        """Open a drop-down list, pick the option called `value` and check that the list shows it. Case and spaces only
        matter when the list has several options that differ in nothing else ("mW" and "MW")."""
        loose, exact = lambda t: _squash(t).casefold(), lambda t: " ".join(t.split())
        want, alike = loose(value), []
        shown = lambda: self._read_value(rec) or ""
        first, drawn = loose(shown()), False
        if exact(shown()) == exact(value):
            return

        def choice(opts, name):
            """The option to pick, else None. alike: the names it could be taken for."""
            hits = [o for o in opts if loose(name(o)) == want]
            alike[:] = dict.fromkeys(exact(name(o)) for o in hits)
            hit = next((o for o in hits if exact(name(o)) == exact(value)), hits[0] if len(alike) == 1 else None)
            if hits and not hit:
                self._close_list(rec)
                raise LookupError(f"{_clip(value)!r} can be any of {', '.join(repr(_clip(n)) for n in alike)}: nothing was "
                                  "changed. Write it as the list does")
            return hit
        label = f"{rec.get('role')} {_clip(rec.get('name') or '')!r}"
        if self._state_now(rec, "CurrentIsEnabled", "enabled") is False:
            raise ValueError(f"{label} is disabled: it cannot be changed now")
        old = set()  # list items of the page that were there before the list opened
        was_open = self._expanded(rec)
        if was_open:
            # A <select> tells its options. In a list that the page draws they are only known by looking before and after
            # it opens. It is not closed to find out: a click on its box can land on an option drawn over it, and Escape
            # can close the dialog around it
            if not self._until(lambda: self._own_options(self._ctl(rec)), 1):
                raise RuntimeError(f"{label} is already open, and its options cannot be told from the rest of the page: "
                                   "nothing was changed. Click the option itself, or close the list and try again")
        else:
            old = {self.reg.id_of(n) for n in self._snap(self._top_of(rec))[1] if n["role"] == "list item"}
            self.click(i)
        names, end = [], time.monotonic() + 3
        while True:
            self.stop()
            time.sleep(0.15)
            own = self._own_options(self._ctl(rec))
            if own:  # a <select>
                names = [c.Name for c in own]
                hit = choice(own, lambda c: c.Name)
                if hit and first == want and len(alike) == 1:
                    self._close_list(rec)  # it was picked already
                    return
                if hit and risky(hit.Name) and not self.confirmed:
                    self._close_list(rec)
                    raise common.GuardBlocked(f"picking {hit.Name!r} is risky: ask the user, then run(..., confirm=True)")
                if hit and hit.IsEnabled:
                    self._pick_with_keys(rec, own, hit)
                    break
                hit = None
                if time.monotonic() >= end - 2:
                    break  # its options are all there at once
            elif was_open:  # a <select> that closed meanwhile: the items left are not its options
                raise RuntimeError(f"{label} closed before picking: nothing was changed, try again")
            else:  # a list the page draws itself
                _, flat = self._snap(self._top_of(rec))
                opts = [n for n in flat if n["role"] == "list item" and self.reg.id_of(n) not in old]
                names = [n["name"] for n in opts]
                hit = choice(opts, lambda n: n["name"])
                if hit and first == want and len(alike) == 1:
                    self._close_list(rec)
                    return
                if hit:
                    self.click(self.reg.id_of(hit))
                    drawn = True
                    break
            if time.monotonic() >= end:
                break
        if not hit:
            self._close_list(rec)
            raise LookupError(f"{label} has no option {_clip(value)!r} to pick: nothing was changed. Options: "
                              + (", ".join(repr(_clip(n)) for n in names[:60]) or "(none could be read)"))
        def done():
            if len(alike) > 1 and loose(shown()) == want:
                return exact(shown()) == exact(value)
            now = loose(shown())
            # one drawn by the page may show a shorter label ("+56" for "Chile (+56)") or tell no value at all
            return now == want or drawn and not self._expanded(rec) and (now != first or not now)
        end = time.monotonic() + 2
        while not (ok := done()) and time.monotonic() < end:
            self.stop()
            time.sleep(0.05)
        if not ok:
            self._close_list(rec)
            raise RuntimeError(f"{label} shows {_clip(self._read_value(rec) or '')!r} after picking {_clip(value)!r}: "
                               "check it before saving")

    def set_value(self, id=None, value="", name=None, role=None):
        self.acted = True
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        inner = self._inner_edit(i, rec)
        if inner != i:
            i, (rec, live) = inner, self._checked(inner)
        h = rec["hwnd"]
        self._reset_wake(h)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        is_chrome = winapi._class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")
        if not rec.get("settable") and not (is_chrome and rec["role"] in ("edit", "combo box")):
            raise ValueError(f"id {id} is not settable")
        if inputs.virtual and is_chrome and self._is_drop_down(rec):
            self._choose(i, rec, value)
            return
        if inputs.virtual and is_chrome:
            self._require_focus(rec, live, h)  # let Chromium process posted click + move DOM focus before Ctrl+A

            def write():
                if value and ("\n" in value or "\r" in value or len(value) > 20 or any(c in value for c in "({[\"'")):
                    # Always replace=True (ctrl+a + backspace + ctrl+v on initial try & retry) so formulas never append
                    self.paste(value, hwnd=h, replace=True, _retry_rec=(rec, live))
                    return
                self._clear_field(rec, h)
                if value:
                    inputs.vtext(value, hwnd=h)

            self._write_checked(rec, h, value, write)
            return
        self._set_text(rec, value)

    def _set_text(self, rec, text):
        """Replace a field's text without bringing its window up. UIA SetValue on a Win32 edit activates the window
        (measured: Notepad jumped in front of the user's), so in background mode a Win32 edit gets EM_SETSEL(all) and
        WM_CHAR (also keeps undo and the modified flag). Anything else gets SetValue, and if that pulled its window
        up, the user's window gets the foreground back."""
        ctl = self._ctl(rec)
        eh = ctl.NativeWindowHandle if inputs.virtual else 0
        cls = winapi._class_name(eh) if eh else ""
        if eh and cls in inputs.EDIT_CLASSES:
            inputs._u32.SendMessageTimeoutW(eh, 0x00B1, 0, -1, 0x0002, 300, None)  # EM_SETSEL all, SMTO_ABORTIFHUNG
            if cls != "Scintilla":
                if "rich" not in cls.lower():  # a classic Edit does not break the line at a lone \n
                    text = re.sub(r"\r\n|\r|\n", "\r\n", text)
                buf = ctypes.create_unicode_buffer(text)
                # EM_REPLACESEL: synchronous, atomic, preserves undo, handles full Unicode/multiline
                if inputs._u32.SendMessageTimeoutW(eh, 0x00C2, 1, ctypes.addressof(buf), 0x0002, 3000, None):
                    return
                # a message that timed out is still applied later: typing the text as well would write it twice
                raise inputs.InputNotDelivered("the app is too busy: the field did not confirm the new text in 3 s and "
                                               "may still take it; observe() and check the field before trying again")
            inputs.vtext(text, hwnd=eh)
            return
        fg0 = winapi._u32.GetForegroundWindow()
        ctl.GetValuePattern().SetValue(text, waitTime=0)
        if inputs.virtual and not inputs.consent and parking._user_window(fg0) and winapi._u32.GetForegroundWindow() != fg0:
            focus._give_foreground(fg0)

    def action(self, id=None, what="invoke", name=None, role=None):
        """Semantic action: invoke | toggle | select | expand | collapse | scroll_into_view | focus."""
        self.acted = True
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        h = rec["hwnd"]
        if what in ("invoke", "toggle", "select") or (  # (in a browser the other two can be a plain click)
                what in ("expand", "collapse") and winapi._class_name(h).startswith("Chrome_WidgetWin_")):
            self._risky_guard(rec)
        self._reset_wake(h)
        c = self._ctl(rec)
        x0, y0, x1, y1 = live["rect"]
        has_rect = x1 > x0 and y1 > y0
        if has_rect:
            cx, cy = self._row_center(rec, live)
            inputs.notify_click(cx, cy)
        if what == "focus":
            if (inputs.virtual and has_rect and rec["role"] in ("edit", "combo box") and not parking._in_front(h)
                    and winapi._class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")):
                self._require_focus(rec, live, h)  # background focus: no window comes to the front
                return None
            if not parking._in_front(h):
                parking._may_take_front()  # UIA SetFocus brings the window to the front
            return c.SetFocus()
        is_chrome = inputs.virtual and winapi._class_name(h).startswith("Chrome_WidgetWin_")
        if is_chrome and what != "scroll_into_view":
            # Chromium UIA action patterns (Invoke/Select/Expand/Collapse/Toggle) activate Chrome_RenderWidgetHostHWND
            # and steal foreground; use read-only state checks + posted virtual clicks (zero focus steal).
            if what in ("expand", "collapse") and rec["role"] == "combo box":
                st = None
                try:
                    ep = c.GetExpandCollapsePattern()
                    st = ep.ExpandCollapseState if ep else None
                except Exception:
                    pass
                if (what == "expand" and st == 1) or (what == "collapse" and st == 0):
                    return None
                cy_mid = (y0 + y1) // 2
                sib = next((n for n in self.flat.get(h, ())
                            if n["role"] == "button" and n["rect"][1] <= cy_mid <= n["rect"][3]
                            and 0 <= n["rect"][0] - x1 <= 40), None)
                if sib and not self._is_drop_down(rec):  # a <select> has no arrow button: that one does something else
                    sx0, sy0, sx1, sy1 = sib["rect"]
                    inputs.vclick_at((sx0 + sx1) // 2, (sy0 + sy1) // 2, hwnd=h)
                    return None
                if what == "collapse":
                    if self._is_drop_down(rec):
                        self._close_list(rec)
                    else:
                        inputs.vkey("escape", hwnd=h)
                    return None
                if has_rect:
                    inputs.vclick_at((x0 + x1) // 2, cy_mid, hwnd=h)
                    return None
            if what in ("expand", "collapse") and rec["role"] == "tree item" and has_rect:
                st = None
                try:
                    ep = c.GetExpandCollapsePattern()
                    st = ep.ExpandCollapseState if ep else None
                except Exception:
                    pass
                if st is None:
                    exp = rec.get("expanded")
                    st = 1 if exp is True else 0 if exp is False else None
                if (what == "expand" and st in (1, 2)) or (what == "collapse" and st in (0, 3)):
                    return None
                cx, row_cy = self._row_center(rec, live)
                live = self._scroll_if_clipped(rec, live, row_cy)
                cx, row_cy = self._row_center(rec, live)
                # W3C ARIA TreeView (Fluent UI / Power Apps / VS Code): focus the item label and press Right/Left
                # (works at any nesting depth, DPI, or horizontal scroll without guessing chevron pixels or stealing focus).
                inputs.vclick_at(cx, row_cy, hwnd=h)
                time.sleep(0.08)
                inputs.vkey("right" if what == "expand" else "left", hwnd=h)
                return None
            if has_rect:
                cx, cy = self._row_center(rec, live)
                live = self._scroll_if_clipped(rec, live, cy)
                cx, cy = self._row_center(rec, live)
                vp = self._viewport_y(rec, live)
                if what == "select" and vp is not None and not (vp[0] + 4 <= cy <= vp[1] - 4):
                    # Element header stayed scrolled outside its visible viewport: fall back to UIA Select()
                    # instead of clicking blank space above/below the tree.
                    p = common._get_pattern(c, "GetSelectionItemPattern")
                    if p:
                        fg0 = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                        try:
                            p.Select(waitTime=0)
                            if not inputs.consent and fg0 and fg0 != h and parking._user_window(fg0) and getattr(winapi._u32, "GetForegroundWindow", lambda: 0)() != fg0:
                                focus._give_foreground(fg0)
                            return None
                        except Exception:
                            pass
                self._spare_user(i, rec, live, lambda: inputs.vclick_at(cx, cy, hwnd=h))
                return None
        if what == "scroll_into_view":
            lbl = self._row_label(rec)
            if lbl and lbl.get("el") is not None:
                try:
                    p_lbl = common._get_pattern(self._ctl(lbl), "GetScrollItemPattern")
                    if p_lbl:
                        return self._into_view(p_lbl, lbl)
                except Exception:
                    pass
        get, meth = {"invoke": ("GetInvokePattern", "Invoke"), "toggle": ("GetTogglePattern", "Toggle"),
                     "select": ("GetSelectionItemPattern", "Select"),
                     "expand": ("GetExpandCollapsePattern", "Expand"),
                     "collapse": ("GetExpandCollapsePattern", "Collapse"),
                     "scroll_into_view": ("GetScrollItemPattern", "ScrollIntoView")}[what]
        p = common._get_pattern(c, get)
        if not p:
            raise ValueError(f"element does not support {what}")
        return self._into_view(p, rec) if what == "scroll_into_view" else getattr(p, meth)(waitTime=0)

    @staticmethod
    def _needs_paste(text):
        """True when Chromium text entry should use atomic Ctrl+V paste instead of WM_CHAR:
        non-BMP chars (emojis would split into unpaired UTF-16 surrogates), newlines, or longer captions
        that Lexical/Draft.js/WhatsApp/Meta Business Suite rich-text editors drop under raw WM_CHAR."""
        return "\n" in text or "\r" in text or len(text) > 20 or any(ord(c) > 0xFFFF for c in text)

    def type(self, text, id=None, name=None, role=None, enter=False, real=False):
        """With a target: SetValue if settable (instant, background) else background virtual click + WM_CHAR/paste.
        Without: background virtual keystrokes into the target window (real=True forces foreground + SendInput).
        enter=True in a chat app (CHAT_APPS) needs confirm=True: Enter sends the message."""
        self.acted = True
        w, rec, live = None, None, None
        if id is not None or name is not None or role is not None:
            i = self._id(id, name, role)
            rec, live = self._checked(i)
            inner = self._inner_edit(i, rec)
            if inner != i:
                rec, live = self._checked(inner)
            w = self._top_of(rec)
        elif not real:
            self._target_there()
        if enter:
            self._chat_guard(w, real=real)  # before anything is typed or set
        if w is not None:
            h = rec["hwnd"]
            x0, y0, x1, y1 = live["rect"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            inputs.notify_move(cx, cy)
            ch_hwnd = inputs._child_target(h, cx, cy)
            is_chrome = winapi._class_name(ch_hwnd).startswith("Chrome_WidgetWin_")
            if rec.get("settable") and not (inputs.virtual and not real and is_chrome):
                try:
                    if enter and inputs.virtual and not real:
                        inputs.vclick_at(cx, cy, hwnd=h)
                    self._set_text(rec, text)
                except inputs.InputNotDelivered:
                    raise  # the app may still take that text: typing it as well would write it twice
                except Exception:
                    pass  # this field cannot be set: type into it below
                else:
                    if enter:
                        if inputs.virtual and not real:
                            time.sleep(0.03)
                            inputs.vkey("enter", hwnd=h)
                        else:
                            self._front(w)
                            inputs.press("enter")
                    return
            if inputs.virtual and not real:
                self._reset_wake(h)
                if is_chrome and self._is_address_bar(rec):
                    # Address bar: click + confirm keyboard focus, paste URL, verify Omnibox received it, ensure Enter navigates
                    if self._beside_user(h):
                        # it only takes keys while its window really has the keyboard: 0.4 s and more, measured
                        raise inputs.UserInFront(
                            "the address bar needs the keyboard, and the user has another window of the same browser in "
                            "front: they would lose keystrokes. Nothing was done. Use "
                            f"open_url({text.strip() if len(text) < 300 else '<the address>'!r}) instead: it opens the "
                            "address in a background window of its own, with this same profile")
                    inputs.vclick_at(cx, cy, hwnd=h)
                    ctl_ab = None
                    try:
                        ctl_ab = self._ctl(rec)
                    except Exception:
                        pass
                    if ctl_ab is not None:
                        if not self._wait_focus(rec, timeout=0.4):
                            inputs.fake_active.discard(h)
                            inputs.vclick_at(cx, cy, hwnd=h)
                            self._wait_focus(rec, timeout=0.4)
                    else:
                        time.sleep(0.08)
                    want = text.strip()
                    for attempt in range(3):
                        if attempt:
                            inputs.fake_active.discard(h)
                            inputs.vclick_at(cx, cy, hwnd=h)
                            if ctl_ab is not None:
                                self._wait_focus(rec, timeout=0.4)
                            else:
                                time.sleep(0.08)
                        inputs.vkey("ctrl+a", hwnd=h)
                        time.sleep(0.05)
                        if attempt:
                            inputs.vkey("backspace", hwnd=h)
                            time.sleep(0.03)
                            inputs.vtext(want, hwnd=h)
                        else:
                            try:
                                self.paste(text, hwnd=h)
                            except RuntimeError:
                                continue
                        ok, shown = self._bar_holds(rec, want, h) if want and ctl_ab is not None else (None, "")
                        if ok is not False:
                            break
                    else:  # a cut address opens another page: never press Enter on it
                        raise RuntimeError(f"the address bar shows {_clip(shown)!r} instead of {_clip(want)!r} after 3 "
                                           "tries. Enter was not pressed: the browser is busy, try again")
                    if enter:
                        time.sleep(0.06)
                        inputs.vkey("enter", hwnd=h)
                        if ctl_ab is not None:
                            time.sleep(0.12)
                            try:
                                if (want and ctl_ab.HasKeyboardFocus
                                        and _bare_url(ctl_ab.GetValuePattern().Value or "") == _bare_url(want)):
                                    inputs.vkey("enter", hwnd=h)
                            except Exception:
                                pass
                    return
                before, seen = self._read_value(rec) if is_chrome and not self._is_secret(rec) else None, False
                tiny = live["rect"][2] - live["rect"][0] < 40 or live["rect"][3] - live["rect"][1] < 12
                if is_chrome:
                    self._require_focus(rec, live, h)
                    if self._needs_paste(text):
                        try:
                            self.paste(text, hwnd=h, _retry_rec=(rec, live))
                        except TypeError:
                            self.paste(text, hwnd=h)
                    elif before == "" and len(text) > 1 and not tiny and rec.get("role") != "document":
                        seen = self._type_into_empty(rec, text, h)
                    else:
                        inputs.vtext(text, hwnd=h)
                else:
                    self._break_guard(text, w)
                    inputs.vclick_at(cx, cy, hwnd=h)
                    time.sleep(0.04)
                    inputs.vtext(text, hwnd=h)
                taken = before is not None and self._check_typed(rec, text, before, enter, seen)
                if enter and taken:  # Enter would go to what the page shows next
                    return "The page took the text by itself and emptied the field: Enter was not pressed"
                if enter:
                    time.sleep(0.04)
                    inputs.vkey("enter", hwnd=h)
                return
            try:
                self._ctl(rec).SetFocus()
            except Exception:
                pass
        if inputs.virtual and not real:
            h = (w or self.resolve()).NativeWindowHandle
            if winapi._class_name(h).startswith("Chrome_WidgetWin_") and self._needs_paste(text):
                self.paste(text, hwnd=h)
            else:
                self._break_guard(text, w)
                inputs.vtext(text, hwnd=h)
            if enter:
                inputs.vkey("enter", hwnd=h)
            return
        self._break_guard(text, w, real=True)
        self._front(w)
        inputs.text(text)
        if enter:
            inputs.press("enter")

    def key(self, spec, times=1, real=False):
        """Shortcut or key into the target window: key('ctrl+s'), key('enter', times=3). Works in background
        by default (real=True forces foreground + scan codes).
        Enter / ctrl+enter in a chat app (CHAT_APPS) needs confirm=True: it sends the message."""
        self.acted = True
        if not real:
            self._target_there()
        if common.presses_enter(spec):
            self._chat_guard(real=real)
        if inputs.virtual and not real:
            w = self.resolve()
            self._reset_wake(w.NativeWindowHandle)
            if not self._browser_key(w, spec, times):
                inputs.vkey(spec, times=times, hwnd=w.NativeWindowHandle)
            return
        self._front()
        inputs.press(spec, times)

    def _browser_key(self, w, spec, times=1):
        """A browser only obeys its own shortcuts (new/close/next tab, reload, back) while its window is active,
        so in the background key('ctrl+t') would do nothing: do it on the browser's own buttons and tabs with the
        virtual mouse instead (no focus change). Page shortcuts (ctrl+a/c/v, a web app's ctrl+s) still go as keys."""
        act = browser.browser_action(spec) if isinstance(spec, str) else None
        h = w.NativeWindowHandle
        if act is None or not winapi._class_name(h).startswith("Chrome_WidgetWin_") or winapi._exe(w.ProcessId).lower() not in browser.BROWSERS:
            return False
        kind, arg = act
        center = lambda n: ((n["rect"][0] + n["rect"][2]) // 2, (n["rect"][1] + n["rect"][3]) // 2)
        def step(k):
            """One shortcut. False: its button or tab was not found."""
            tree = self._tree(w, h in self.ghosts)
            page = {id(n) for doc in _top_docs(tree) for n in all_nodes(doc)}  # its own "Back" is not the browser's
            nodes = flatten(tree)
            all_tabs = [n for n in nodes if n["role"] == "tab item"]
            strip_tabs = [n for n in all_tabs if self._is_strip_tab(h, n["rect"][1])]
            tabs = strip_tabs or all_tabs
            sel = next((i for i, t in enumerate(tabs) if t.get("selected")), None)
            target = None
            if kind == "button":
                target = next((n for n in nodes if n["role"] == "button" and id(n) not in page
                               and n["name"].strip().lower() in _BTN[arg]), None)
            elif kind == "close_tab" and sel is not None:
                r = tabs[sel]["rect"]
                target = next((n for n in nodes if n["role"] == "button" and n["name"].strip().lower() in _BTN["close"]
                               and r[0] <= center(n)[0] <= r[2] and r[1] <= center(n)[1] <= r[3]), None)
            elif kind == "tab" and tabs:
                i = {"next": ((sel or 0) + 1) % len(tabs), "prev": ((sel or 0) - 1) % len(tabs),
                     "last": len(tabs) - 1}.get(arg, arg)
                target = tabs[i] if isinstance(i, int) and 0 <= i < len(tabs) else None
            if target is None:
                return False
            inputs.vclick_at(*center(target), hwnd=h)
            # When opening a new tab (ctrl+t) in a visible/exposed side-monitor browser window, detach that new tab
            # into its own Ghost window so the user's active tab is never switched away. Covered/background/ghost
            # browsers keep the new tab inside `h` so Chromium never spawns/flashes a new window over the user.
            if (kind == "button" and arg == "new_tab" and times == 1 and len(tabs) >= 1
                    and h != getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                    and h not in getattr(self, "detached", ())
                    and not self._is_covered_bg(h)
                    and getattr(self, "auto", None) is not None):
                end_nt = time.monotonic() + 0.45
                while time.monotonic() < end_nt:
                    time.sleep(0.06)
                    try:
                        nodes2 = flatten(self._tree(w, h in self.ghosts))
                        all2 = [n for n in nodes2 if n["role"] == "tab item"]
                        tabs2 = [n for n in all2 if self._is_strip_tab(h, n["rect"][1])] or all2
                        if len(tabs2) > len(tabs):
                            nt = next((t for t in reversed(tabs2) if t.get("selected")), tabs2[-1])
                            nt_rec = {**nt, "hwnd": h}
                            self.detach_tab(nt_rec, nt_rec)
                            break
                    except Exception:
                        break
            return True

        for k in range(times):
            if k:
                time.sleep(0.15)  # let the tab strip update before the next one
            done = (inputs.in_user_pause(f"send {spec!r}", lambda: step(k)) if self._beside_user(h) else step(k))
            if not done:
                if k == 0:
                    return False  # not found (other language, odd layout): send the keys as asked
                break
        return True

    def menu(self, *path, target=None):
        """Run a classic Win32 menu command by its item names, e.g. menu("Archivo", "Abrir..."): reads the window's
        menu bar and posts WM_COMMAND, so it needs no focus, no visible menu and no locale-dependent shortcut
        (works on a covered or minimized window). Names match ignoring '&', the shortcut text and case (a prefix
        is enough). Returns the command text. Raises LookupError when the window has no such menu."""
        if not path:
            raise ValueError('menu() needs the item names, e.g. menu("File", "Open...")')
        if target is None:
            self._target_there()
        h = self.resolve(target).NativeWindowHandle
        menu, item_id, label = winapi._mu.GetMenu(h), None, ""
        if not menu:
            raise LookupError(f"window {h} has no classic menu bar; use click(name=..., role='menu item')")
        for depth, want in enumerate(path):
            want_c = clipboard._menu_text(want)
            items = []
            for i in range(winapi._mu.GetMenuItemCount(menu)):
                buf = ctypes.create_unicode_buffer(256)
                winapi._mu.GetMenuStringW(menu, i, buf, 256, 0x400)  # MF_BYPOSITION
                items.append((i, buf.value))
            hit = (next((x for x in items if clipboard._menu_text(x[1]) == want_c), None)
                   or next((x for x in items if want_c and clipboard._menu_text(x[1]).startswith(want_c)), None))
            if hit is None:
                raise LookupError(f"no menu item {want!r}; items: {[clipboard._menu_text(t) for _, t in items if t]}")
            label = hit[1]
            if depth < len(path) - 1:
                menu = winapi._mu.GetSubMenu(menu, hit[0])
                if not menu:
                    raise LookupError(f"menu item {want!r} has no submenu")
            else:
                item_id = winapi._mu.GetMenuItemID(menu, hit[0])
                if item_id in (0, 0xFFFFFFFF):
                    raise LookupError(f"menu item {want!r} opens a submenu; name its item too")
        if risky(clipboard._menu_text(label)) and not self.confirmed:
            raise common.GuardBlocked(f"menu {label!r} is risky: ask the user, then run(..., confirm=True)")
        self.acted = True
        if not winapi._mu.PostMessageW(h, 0x0111, item_id, 0):  # WM_COMMAND, as the menu itself would send
            raise RuntimeError(f"could not post the menu command to window {h}")
        return clipboard._menu_text(label)

    def scroll(self, id=None, dir="down", n=3, name=None, role=None, real=False):
        if dir not in ("up", "down"):
            raise ValueError(f"scroll(): dir={dir!r} is not possible here, only 'up' or 'down'")
        page = id is None and name is None and role is None
        self.acted = True
        i = self._id(id, name, role, anything=True) if page else self._id(id, name, role)
        try:
            rec, live = self._checked(i, allow_container_rename=True)
        except TypeError:
            rec, live = self._checked(i)
        h = rec["hwnd"]
        self._reset_wake(h)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if inputs.virtual and not real:
            is_chrome = winapi._class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")
            if is_chrome and h != winapi._u32.GetForegroundWindow():
                # Chromium drops WM_MOUSEWHEEL when WindowFromPoint misses a covered/off-screen window:
                # try UIA ScrollPattern on rec (or its tightest scrollable ancestor), else ScrollIntoView on a
                # child item (virtualized trees/lists), else focus + keyboard scroll.
                ro, lo = rec.get("win_origin"), live.get("win_origin")
                dx = (lo[0] - ro[0]) if (ro and lo) else 0
                dy = (lo[1] - ro[1]) if (ro and lo) else 0
                scroll_cand = rec if rec.get("scrollable") else next(
                    (n for n in reversed(getattr(self, "flat", {}).get(h, ()))
                     if n.get("scrollable") and n["role"] != "document"
                     and n["rect"][0] + dx <= x0 and n["rect"][1] + dy <= y0
                     and n["rect"][2] + dx >= x1 and n["rect"][3] + dy >= y1),
                    None)
                cands = [scroll_cand] if scroll_cand is not None else []
                if page:  # the page itself: its largest part that scrolls up and down
                    _, flat = self._snap(self._window(h) or self.win)  # an old one may hold a view that is no longer there
                    cands = sorted((n for n in _active_nodes(flat) if n.get("scrollable")),
                                   key=lambda n: (n["rect"][0] - n["rect"][2]) * (n["rect"][3] - n["rect"][1]))
                for scroll_cand in cands:
                    try:
                        ctl_s = self._ctl(scroll_cand)
                        sp = ctl_s.GetScrollPattern() if hasattr(ctl_s, "GetScrollPattern") else ctl_s.GetPattern(10004)
                        if sp and sp.VerticallyScrollable:
                            amt = 0 if dir == "up" else 3  # LargeDecrement / LargeIncrement (2 = NoAmount)
                            for _ in range(max(1, (abs(n) + 2) // 3)):
                                self._scroll_and_wait(functools.partial(sp.Scroll, 2, amt),
                                                      lambda: sp.VerticalScrollPercent)
                            return
                    except Exception:
                        pass
                if rec["role"] in ("tree", "list", "table"):
                    clip_y = rec.get("clip_y")
                    vy0, vy1 = (clip_y[0] + dy, clip_y[1] + dy) if clip_y else (y0, y1)
                    items = [m for m in getattr(self, "flat", {}).get(h, ())
                             if m["role"] in ("tree item", "list item", "data item")
                             and m["rect"][0] + dx >= x0 - 4 and m["rect"][2] + dx <= x1 + 60]
                    target_item = None
                    if items:
                        if dir == "down":
                            below = [m for m in items if m["rect"][1] + dy >= vy1 - 20]
                            target_item = below[min(max(0, abs(n) - 1), len(below) - 1)] if below else items[-1]
                        else:
                            above = [m for m in items if m["rect"][1] + dy < vy0 + 4 or m["rect"][3] + dy <= vy0 + 20]
                            target_item = above[-min(max(1, abs(n)), len(above))] if above else items[0]
                    if target_item is not None:
                        try:
                            tgt = self._row_label(target_item)
                            tgt = tgt if (tgt and tgt.get("el") is not None) else target_item
                            sip = common._get_pattern(self._ctl(tgt), "GetScrollItemPattern")
                            if sip:
                                self._into_view(sip, tgt)
                                return
                        except Exception:
                            pass
                if page:  # the click below would press whatever is in the middle of the page
                    raise LookupError("scroll(): nothing here scrolls as a whole; say what to scroll: scroll(id, 'down')")
                spot = self._quiet_point(rec, live)
                if spot is None:
                    raise LookupError("scroll(): this does not scroll by itself, and a click to give it the keyboard would "
                                      "press something in it; scroll() the page or a list that holds it")
                inputs.vclick_at(*spot, hwnd=h)
                self._wait_focus(rec, timeout=0.35)
                time.sleep(0.08)
                key = ("pgup" if dir == "up" else "pgdn") if abs(n) >= 3 else ("up" if dir == "up" else "down")
                times = max(1, (abs(n) + 2) // 3) if abs(n) >= 3 else max(1, abs(n))
                inputs.vkey(key, times=times, hwnd=h)
                return
            inputs.vwheel(n if dir == "up" else -n, cx, cy, hwnd=h)
            return
        inputs.move(cx, cy, real=True)
        inputs.wheel(n if dir == "up" else -n, real=True)

    @staticmethod
    def _find_dialog_edit(dh):
        """Find the file-name Win32 Edit HWND inside a #32770 Common Item Dialog (locale-independent via ID 1148)."""
        item = inputs._u32.GetDlgItem(dh, 1148)  # cmb13 (ComboBoxEx32) or edt1 (Edit)
        if not item:
            return 0
        if winapi._class_name(item) in inputs.EDIT_CLASSES:
            return item
        found = []

        @winapi._ENUM_PROC
        def _cb(ch, _):
            if winapi._class_name(ch) in inputs.EDIT_CLASSES:
                found.append(ch)
                return False
            return True

        inputs._u32.EnumChildWindows(item, _cb, 0)
        return found[0] if found else 0

    def upload(self, paths, id=None, name=None, role=None, timeout=8.0):
        """Upload one or more local files through a browser/app's native #32770 file picker in the background
        (zero focus steal, locale-independent). Clicks id/name/role to trigger the picker (or uses an already-open
        #32770 dialog when omitted), sets the file path(s), submits via WM_COMMAND(IDOK), and returns focus to
        the parent window."""
        self.stop()
        self.acted = True
        raw = [paths] if isinstance(paths, (str, os.PathLike)) else list(paths)
        if not raw:
            raise ValueError("upload() requires at least one file path")
        abs_paths = [os.path.abspath(os.fspath(p)) for p in raw]
        for ap in abs_paths:
            if not os.path.exists(ap):
                raise FileNotFoundError(ap)
        if len(abs_paths) > 1 and len({os.path.dirname(p) for p in abs_paths}) > 1:
            raise ValueError("upload() multiple files must be in the same folder")
        pre_dlgs = {x for x in winapi._top_hwnds() if winapi._class_name(x) == "#32770"}
        parent_h = 0
        dh = 0
        if id is not None or name is not None or role is not None:
            i = self._id(id, name, role)
            rec = self._rec(i)
            parent_h = rec["hwnd"]
            self.ensure_ghost(parent_h)
            if getattr(self, "parker", None) and (parent_h in self.ghosts or parent_h in self.__dict__.get("_awake_bg", ())):
                self.parker.start()
            self.click(i)
            pid = winapi._pid(parent_h)
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                self.stop()
                dh = winapi._dialog_of(parent_h) or 0
                if not dh:
                    for cand in winapi._top_hwnds():
                        if cand not in pre_dlgs and winapi._class_name(cand) == "#32770" and (
                            winapi._root_owner(cand) == parent_h or winapi._pid(cand) == pid
                        ):
                            dh = cand
                            break
                if dh:
                    break
                time.sleep(0.03)
        else:
            self._target_there()
            w = self.resolve()
            h = w.NativeWindowHandle
            if winapi._class_name(h) == "#32770":
                dh = h
                parent_h = winapi._root_owner(dh) or self.__dict__.get("_dialog_owners", {}).get(dh, 0)
            else:
                parent_h = h
                end = time.monotonic() + min(timeout, 2.0)
                while time.monotonic() < end:
                    dh = winapi._dialog_of(parent_h) or 0
                    if dh:
                        break
                    time.sleep(0.03)
        if not dh:
            raise TimeoutError(f"file picker dialog did not open within {timeout}s")
        if parent_h and parent_h != dh:
            self.__dict__.setdefault("_dialog_owners", {})[dh] = parent_h
            if getattr(self, "parker", None) and (parent_h in self.ghosts or parent_h in self.__dict__.get("_awake_bg", ())):
                self._park_dialog(dh)
        # Wait briefly for Common Item Dialog child controls to finish initializing
        eh = 0
        end_edit = time.monotonic() + 2.0
        while time.monotonic() < end_edit:
            eh = self._find_dialog_edit(dh)
            if eh:
                break
            time.sleep(0.03)

        def _submit_text(payload):
            if eh:
                inputs._u32.SendMessageTimeoutW(eh, 0x00B1, 0, -1, 0x0002, 300, None)  # EM_SETSEL all
                inputs.vtext(payload, hwnd=eh)
            else:
                dlg_w = self.auto.ControlFromHandle(dh)
                self.win = dlg_w
                _, flat = self._snap(dlg_w)
                ed = next((n for n in flat if n["role"] == "edit" and n["name"].rstrip().endswith(":")), None)
                if not ed:
                    raise LookupError("file-name edit box not found in file dialog")
                self._set_text(ed, payload)
            time.sleep(0.03)
            inputs._dialog_default(dh)

        if len(abs_paths) == 1:
            _submit_text(abs_paths[0])
        else:
            folder = os.path.dirname(abs_paths[0])
            title0 = winapi._title(dh)
            _submit_text(folder)
            end_nav = time.monotonic() + 0.50
            while time.monotonic() < end_nav and winapi._u32.IsWindow(dh):
                time.sleep(0.03)
                eh_now = self._find_dialog_edit(dh) or eh
                if winapi._title(dh) != title0:
                    eh = eh_now
                    break
                if eh_now:
                    res = ctypes.c_size_t(len(folder))
                    try:
                        ok = inputs._u32.SendMessageTimeoutW(eh_now, 0x000E, 0, 0, 0x0002, 100, ctypes.byref(res))
                        if ok and res.value != len(folder):
                            eh = eh_now
                            break
                    except Exception:
                        pass
            eh = self._find_dialog_edit(dh) or eh
            _submit_text(" ".join(f'"{os.path.basename(p)}"' for p in abs_paths))
        end_close = time.monotonic() + 4.0
        while time.monotonic() < end_close and winapi._u32.IsWindow(dh):
            time.sleep(0.03)
        if winapi._u32.IsWindow(dh):
            raise TimeoutError("file picker dialog did not accept the file(s); check path or file filter")
        if parent_h and winapi._u32.IsWindow(parent_h):
            pw = self.auto.ControlFromHandle(parent_h)
            if pw is not None:
                self.win = pw
            self._reset_wake(parent_h)
        names = ", ".join(os.path.basename(p) for p in abs_paths)
        return f"uploaded {len(abs_paths)} file(s): {names}"

    def _wake_again(self):
        if inputs.virtual and self.win is not None and self._alive(self.win):
            self._reset_wake(self.win.NativeWindowHandle)

    def _skips_address_bar(self, name, role):
        """role="edit" alone in a browser means a field of the page."""
        if name is not None or role is None or role.lower() != "edit":
            return False
        try:
            wh = self.win.NativeWindowHandle if self._alive(self.win) else 0
            return bool(wh and winapi._exe(winapi._pid(wh)).lower() in browser.BROWSERS)
        except Exception:
            return False

    def _page_blank(self):
        h = self.__dict__.get("_win_hwnd", 0)
        flat = self.__dict__.get("flat", {}).get(h)
        return bool(flat) and winapi._class_name(h) == "Chrome_WidgetWin_1" and _needs_wake(flat[0])

    def _wait_gone(self, name, role, timeout):
        """True once the element is missing from two reads in a row: a page that redraws is blank for a moment."""
        end, missing, refresh, seen = time.time() + timeout, 0, time.time() + 1.5, False
        exact, blank, was = False, 0, set()  # blank: when the page went blank
        acted, page_only = self.__dict__.get("_acted_at"), self._skips_address_bar(name, role)
        while True:
            self.stop()
            if time.time() >= refresh:
                refresh = time.time() + 2.0
                self._wake_again()
            try:
                ids = self.find(role=role, name=name, raw=True, fresh=True)
                if page_only:
                    ids = [i for i in ids if not self._is_address_bar(self.reg.rec.get(i, {}))]
                loose = self._only_loose(ids, name)
                exact = exact or bool(ids) and not loose
                if exact and loose:
                    ids = []  # what was there is gone; this one only has a similar name
                ids = same_element(ids, name, self.reg.rec, was)
                seen = seen or bool(ids)
                blank = 0 if ids or not self._page_blank() else blank or time.time()
                # a page being drawn again says nothing about what is there; some pages never fill in, though
                if not (blank and time.time() - blank < common.BLANK_WAIT):
                    missing = 0 if ids else missing + 1
            except inputs.TargetClosed:
                return True  # it went away with its window
            except Exception as err:
                if type(err).__name__ != "COMError":
                    raise
                missing = blank = 0
            late = time.time() >= end
            if missing > 1 and (seen or late or acted is None or time.perf_counter() - acted >= common.SHOW_UP):
                return True
            if late and not missing and not blank:
                raise TimeoutError(f"{name or role!r} still there after {timeout}s")
            time.sleep(0.15)

    def wait_for(self, name=None, role=None, timeout=5.0, gone=False):
        """id of the element once it shows up; gone=True: True once it is no longer there."""
        if name is None and role is None:
            raise ValueError("wait_for() requires name and/or role")
        if gone:
            was = self.win
            self._wait_gone(name, role, timeout)
            if self.win is not was and not self._alive(self.win) and self._alive(was):
                self.win = was  # it went away with its own window (a splash): the work goes on in the one before
            return True
        skip_addr = self._skips_address_bar(name, role)
        end = time.time() + timeout
        refresh = time.time() + 1.5
        closed, loose, exact_until = None, None, time.time() + common.EXACT_WAIT
        while time.time() < end:
            self.stop()
            if time.time() >= refresh:
                # A background page can go on showing an old tree after a menu or dialog opened: wake it again.
                refresh = time.time() + 2.0
                self._wake_again()
            try:
                ids = self.find(role=role, name=name, raw=True, fresh=True)
            except inputs.TargetClosed as err:
                closed, ids = err, ()  # its next window may still be on the way
            except Exception as err:
                if type(err).__name__ == "COMError":
                    time.sleep(0.15)
                    continue
                raise
            if skip_addr and ids and getattr(self, "reg", None) is not None:
                ids = [i for i in ids if not self._is_address_bar(self.reg.rec.get(i, {}))]
            if ids and (not self._only_loose(ids, name) or time.time() >= exact_until):
                return ids[0]
            loose = ids[0] if ids else None
            time.sleep(0.15)
        if loose is not None:
            return loose
        if closed is not None and self._target_lost():
            raise closed
        what = f"{name!r} (role={role!r})" if role is not None else repr(name)
        raise TimeoutError(f"{what} not found in {timeout}s{self._instead(role, name)}. "
                           "If show() displays it, use click_text() or click_xy()"
                           + (self._skipped_windows() if self.win is not None else ""))

    def focus(self, target=None, hwnd=None, title=None):
        """Bring a window to front and target it: focus(hwnd=...), focus(title=...) or positional."""
        self.acted = True
        what = hwnd if hwnd is not None else title if title is not None else target
        if what is None:
            self._target_there()
        w = self.resolve(what)
        if not parking._in_front(w.NativeWindowHandle):
            parking._may_take_front()  # before un-minimizing: refused means the window stays where it was
        self.unghost(w.NativeWindowHandle, minimize=False)
        self._front(w)
        self.win = w
        return w.Name

    def app(self, cmd, title=None, timeout=15.0, background=False):
        """Launch a program / path / URI (e.g. shell:AppsFolder\\<AUMID>) and target its window."""
        ok, exists = bool(self.__dict__.get("confirmed")), os.path.exists(cmd)
        if not exists:  # %LOCALAPPDATA%\x.exe, as cmd.exe reads it (os.path.expandvars also takes PowerShell's $path)
            cmd = re.sub(r"%([^%]+)%", lambda m: os.environ.get(m[1], m[0]), cmd)
            exists = os.path.exists(cmd)
        if not ok and not exists and common.runs_commands(cmd):
            raise common.GuardBlocked(f"app({cmd!r}) would run commands: ask the user, then run(..., confirm=True)")
        if re.match(r"\s*https?:", cmd, re.I):
            raise ValueError("app() does not open web pages: open_url('https://...') opens one in the background")
        self.acted = True
        before = set(winapi._top_hwnds()) - self.hidden
        fg0 = winapi._u32.GetForegroundWindow()
        keep = inputs.virtual and not inputs.consent and parking._user_window(fg0)  # the user's game/video/work stays in front
        if re.match(r"^[a-z][a-z0-9+.-]+:", cmd, re.I):  # (one letter is a drive)
            os.startfile(cmd)  # URI / shell: activation runs outside our process tree
        else:
            self._spawn(f'"{cmd}"' if exists else cmd, show=7 if background else 4 if keep else None,
                        **({"shell": True} if ok else {}))
        end = time.time() + timeout
        transient = None
        tl = title.lower() if title else None
        use_win32 = "_wins" not in self.__dict__ and getattr(self, "auto", None) is not None
        while time.time() < end:
            self.stop()
            new = []
            if use_win32:
                for h in winapi._top_hwnds():
                    if h in before or h in self.hidden:
                        continue
                    nm = winapi._title(h)
                    if not nm and not winapi._modal(h):
                        continue
                    if winapi._exe(winapi._pid(h)).lower() in common.SHELL_HOSTS:
                        continue
                    if tl and tl not in nm.lower():
                        continue
                    w = self.auto.ControlFromHandle(h)
                    if w is not None:
                        new.append((h, w, nm))
                        break
            else:
                for h, w in self._wins().items():
                    if h in before or not self._usable(w):
                        continue
                    nm = self._win_name(w, h)
                    if not tl or tl in nm.lower():
                        new.append((h, w, nm))
            if new:
                h, w, nm = new[0]
                self._guard(w)
                was_alive = self._alive(w)
                note = ""
                if background:
                    self.minimize(h)
                if keep:
                    note = self._keep_front(fg0, h, before)
                elif background:
                    pass
                elif not inputs.virtual:
                    try:
                        self._front(w)
                    except Exception as e:  # keep going (the window exists) but say it is not in front
                        note = f" (not brought to front: {e})"
                dead = was_alive and not self._alive(w)
                final_name = None
                if not dead:
                    try:
                        final_name = w.Name or nm
                    except Exception:
                        dead = not self._alive(w)
                        final_name = winapi._title(h) or nm
                if dead:
                    # Transient window (single-instance browser handoff or splash screen): never point self.win
                    # at a dead window or crash with COMError reading w.Name.
                    before.add(h)
                    transient = nm or transient or cmd
                    end = min(end, time.time() + 0.6)
                    continue
                self.win = w
                self.before = set(winapi._top_hwnds()) - self.hidden
                return (final_name or nm) + note
            time.sleep(0.08)
        if transient is not None:
            self.before = set(winapi._top_hwnds()) - self.hidden
            if self._alive(self.win):
                prev = self._win_name(self.win, self.win.NativeWindowHandle)
                return f"{prev or transient} (handed off to existing window)"
            return f"{transient} (transient window closed)"
        raise TimeoutError(f"no new window after launching {cmd!r}")

    def open_url(self, url, timeout=20.0):
        """Open an address without the address bar: in a tab of a background window of winhands' own, in the browser
        and profile of the target window. That window becomes the target. The address reaches it through a file: no
        keys, no clipboard. key('ctrl+w') closes the tab; observe(<hwnd>) goes back to another window."""
        self.stop()
        self.acted = True
        url = str(url).strip()
        if not re.match(r"https?://[^\s/]", url, re.I):
            raise ValueError(f"open_url() needs a whole http(s) address, not {_clip(url)!r}")
        self._target_there()
        # the target can be its own window, with a page of the denylist in view: no reason to refuse other addresses
        target = self.__dict__.get("_win_hwnd") or (self.win.NativeWindowHandle if self._alive(self.win) else 0)
        own = next((c for c, got in self.__dict__.get("_openers", {}).items() if got[0] == target), None)
        cmd = own or browser._browser_command(self.resolve().NativeWindowHandle)
        if not cmd:
            raise RuntimeError("open_url() opens the address in the browser and profile of the target window, and the "
                               "target is not a window of a known browser: observe(target='Brave') first")
        if not own and browser._private_window(self.auto.ControlFromHandle(self.resolve().NativeWindowHandle)) is not False:
            raise RuntimeError("open_url() opens the address in the normal profile, with its history and accounts, and the "
                               "target is a private window, or it could not be told. Nothing was opened: use the address "
                               "bar of that window")
        came_from = self.win.NativeWindowHandle if self._alive(self.win) else 0
        try:
            return self._open_in_opener(cmd, url, timeout, came_from)
        finally:
            # nothing was opened: the target is still the window from before, not the page of winhands
            if self.__dict__.pop("_nothing_open", False) and came_from and winapi._u32.IsWindow(came_from):
                self.win = self.auto.ControlFromHandle(came_from)

    def _open_in_opener(self, cmd, url, timeout, came_from):
        self._nothing_open = True
        h, mark, js = self._opener(cmd)
        if came_from != h:
            self._before_opener = came_from
        shows = lambda: winapi._title(h).startswith(mark)
        # Marked as a child window until the tab is open, its own window cannot take the keyboard from the user's window of
        # the same browser. Not while the page loads: a bubble or dialog made meanwhile would never have an owner, and
        # nothing would keep it off the user's screen (measured)
        with inputs._as_child(h):
            if not shows():
                tab = []  # a busy browser can give its window without its tabs for a moment
                if self._until(lambda: tab.append(self._opener_tab(h, mark)) or tab[-1], 3):
                    self._click_center(tab[-1], h)
                    self._until(shows, 3)
            btn = self._opener_button(h, shows)
            if not btn:
                raise RuntimeError("the page of winhands that opens addresses does not answer. Nothing was opened: try again")
            try:
                js.write_text("self.next = " + json.dumps(url), encoding="utf-8")
                self._click_center(btn, h)
                if not self._until(lambda: not shows(), 6):
                    raise RuntimeError("the browser did not open the address in 6 s. It is busy and may still open it: "
                                       "look at windows() before you try again")
                self._nothing_open = False
            finally:
                js.unlink(missing_ok=True)
                self.__dict__.get("flat", {}).pop(h, None)  # find() must not answer with the page before
        loaded = self._until_titled(h, timeout, mark)
        title = winapi._title(h)
        if title.startswith(mark):
            self._nothing_open = True
            raise TimeoutError("no page was left open: the address was probably a download, and the browser closed its tab")
        if not loaded and browser._no_page_yet(title):  # a title that keeps changing has loaded
            raise TimeoutError(f"the page has not loaded after {timeout:g} s: its window shows {title!r}. It may be slow, or "
                               "a download. wait_for() what you need there")
        self._guard(self.win)  # the page itself can be on the denylist: said now, not at the next step
        return title

    def _until(self, ok, timeout):
        end = time.monotonic() + timeout
        while not ok():
            self.stop()
            if time.monotonic() >= end:
                return False
            time.sleep(0.03)
        return True

    def _until_titled(self, h, timeout, mark):
        """The page has loaded: its window has a title, and it has not changed for 0.6 s (redirections). False also when
        its tab was closed and the page of winhands (mark) is in view again."""
        end, last, since = time.monotonic() + timeout, None, 0.0
        while time.monotonic() < end:
            self.stop()
            if not winapi._u32.IsWindow(h):
                raise inputs.TargetClosed("the window that was opening the address was closed: the page is gone")
            t, now = winapi._title(h), time.monotonic()
            if t != last:
                last, since = t, now
            elif not browser._no_page_yet(t) and now - since >= 0.6:
                return not t.startswith(mark)
            time.sleep(0.03)
        return False

    def _click_center(self, node, h):
        r = node["rect"]
        inputs.vclick_at((r[0] + r[2]) // 2, (r[1] + r[3]) // 2, hwnd=h)

    def _opener_nodes(self, h):
        return flatten(self._tree(self.auto.ControlFromHandle(h), h in self.ghosts))

    def _opener_tab(self, h, mark):  # Brave names a tab "Uso de memoria de <title>: 18,8 MB" (mark: unique)
        return next((n for n in self._opener_nodes(h) if n["role"] == "tab item" and mark in n["name"]), None)

    def _opener_button(self, h, shows, timeout=5.0):
        """Button of winhands' own page, once the browser gives it with its place: the window has its title a little
        before the page can be read. None when it does not come in time, or another page is in front."""
        got = []

        def ready():
            if not winapi._u32.IsWindow(h):
                raise inputs.TargetClosed("the window that opens addresses was closed: nothing was opened")
            got[:] = [n for n in self._opener_nodes(h) if n["role"] == "button" and n["name"] == "Open address"
                      and n["rect"][2] > n["rect"][0] and n["rect"][3] > n["rect"][1]]
            return bool(got) and shows()
        return got[0] if self._until(ready, timeout) else None

    def _opener(self, cmd):
        """(window, title mark, file) of the page that opens addresses for this browser and profile. Made once."""
        openers = self.__dict__.setdefault("_openers", {})
        got = openers.get(cmd)
        if got and winapi._u32.IsWindow(got[0]):
            self.win = self.auto.ControlFromHandle(got[0])
            try:
                self.resolve()
            except PermissionError:  # it shows a page of the denylist: that window is not touched again
                got = None  # its entry stays until the new one: it says whose window that is
            if got and (winapi._title(got[0]).startswith(got[1]) or self._opener_tab(got[0], got[1])):
                return got
        folder = winapi._GHOST_DIR / "open"
        folder.mkdir(parents=True, exist_ok=True)
        for f in folder.glob("open-*"):  # left by sessions that are gone
            pid = f.name.split("-")[1]
            if pid.isdigit() and int(pid) != os.getpid() and not winapi._alive_pid(int(pid)):
                f.unlink(missing_ok=True)
        name = f"open-{os.getpid()}-{int(time.time() * 1000)}"
        lost = self.__dict__.setdefault("_lost_openers", [])  # the browser was too slow: their window may be open by now
        for item in list(lost):
            late = self._opener_window(item[1]) if item[0] == cmd else 0
            if late:
                self.minimize(late)
                lost.remove(item)
                openers[cmd] = got = (late, *item[1:])
                return got
        page, mark = folder / f"{name}.html", "winhands " + name
        page.write_text(browser.OPENER % {"mark": mark, "name": name}, encoding="utf-8")

        def launch():
            inputs._look()
            lost.append((cmd, mark, folder / f"{name}.js"))
            self.app(f'{cmd} --new-window "{page.as_uri()}"', title=mark, timeout=30, background=True)
        fg = winapi._u32.GetForegroundWindow()
        front = (winapi._root_owner(fg) or fg) if fg else 0
        if front and parking._user_window(front) and "\\" + winapi._exe(winapi._pid(front)).lower() in cmd.lower():
            inputs.in_user_pause("open its window for addresses", launch)
        else:
            launch()
        h = self.win.NativeWindowHandle if self.win else 0
        if not winapi._u32.IsWindow(h) or not winapi._title(h).startswith(mark):  # app() leaves the target when the window is gone
            raise RuntimeError("the window that opens addresses was closed at once. Nothing was opened: try again")
        self.resolve()
        openers[cmd] = got = (h, mark, folder / f"{name}.js")
        lost.pop()
        return got

    def _opener_window(self, mark):
        return next((h for h in winapi._top_hwnds() if winapi._title(h).startswith(mark)), 0)

    def close_openers(self):
        """The task is over: close the windows that open addresses, unless they hold a page the agent opened."""
        for cmd, (h, mark, js) in list(self.__dict__.get("_openers", {}).items()):
            try:
                if winapi._u32.IsWindow(h):
                    tabs = [n for n in self._opener_nodes(h) if n["role"] == "tab item" and self._is_strip_tab(h, n["rect"][1])]
                    if not winapi._title(h).startswith(mark) or len(tabs) != 1:
                        continue
                    winapi._u32.PostMessageW(h, 0x0010, 0, 0)  # WM_CLOSE
                    if self.__dict__.get("_win_hwnd") == h:  # we closed it: the target is the one from before
                        was = self.__dict__.get("_before_opener", 0)
                        self.win = self.auto.ControlFromHandle(was) if was and winapi._u32.IsWindow(was) else None
                js.with_suffix(".html").unlink(missing_ok=True)
                self._openers.pop(cmd, None)
            except Exception:
                pass  # best effort: the page says what it is
        for item in list(self.__dict__.get("_lost_openers", ())):
            h = self._opener_window(item[1])
            if h:
                winapi._u32.PostMessageW(h, 0x0010, 0, 0)
                item[2].with_suffix(".html").unlink(missing_ok=True)
                self._lost_openers.remove(item)

    def wait_window(self, title=None, exe=None, timeout=30.0):
        """Block until a top-level window matching title substring and/or exe name exists, then target it."""
        t, e, end = (title or "").lower(), (exe or "").lower(), time.time() + timeout
        use_win32 = "_wins" not in self.__dict__ and getattr(self, "auto", None) is not None
        hidden = self.__dict__.get("hidden") or ()
        while True:
            self.stop()
            if use_win32:
                for h in winapi._top_hwnds():
                    if h in hidden:
                        continue
                    nm = winapi._title(h)
                    if not nm or (t and t not in nm.lower()):
                        continue
                    ex = winapi._exe(winapi._pid(h)).lower()
                    if ex in common.SHELL_HOSTS or (e and ex != e):
                        continue
                    w = self.auto.ControlFromHandle(h)
                    if w is not None:
                        self._guard(w)
                        self.win = w
                        return self._win_name(w, h) or nm
            else:
                for w in self._wins().values():
                    try:
                        ok = self._usable(w) and t in (w.Name or "").lower() and (not e or winapi._exe(w.ProcessId).lower() == e)
                    except Exception:
                        continue
                    if ok:
                        self._guard(w)
                        self.win = w
                        return w.Name
            if time.time() >= end:
                break
            time.sleep(0.08)
        raise TimeoutError(f"no window title~{title!r} exe={exe!r} after {timeout}s")

    reclaim = None  # reclaim(hwnd) -> bool: the server's FocusGuard way past Windows' foreground lock

    def _keep_front(self, fg0, h, before=()):
        """app() opened a window while the user has another one in front (a game, a video, their work): if the new
        window took the foreground, hand it back (retrying briefly while Chromium finishes activating); if it shows
        on top, put it right behind the user's window. A window the user switched to meanwhile is theirs: followed."""
        for _ in range(4):
            time.sleep(0.12)
            fg = winapi._u32.GetForegroundWindow()
            if before and fg and fg != fg0 and fg in before and fg != h and parking._user_window(fg) and inputs.user_idle() < 1.5:
                fg0 = fg
            if winapi._u32.IsWindow(fg0) and fg != fg0:
                if not focus._give_foreground(fg0) and self.reclaim:
                    self.reclaim(fg0)
            if winapi._u32.IsWindow(h) and not winapi._u32.IsIconic(h):
                winapi._slot_behind(h, fg0, 0, 0, 0, 0, 0x0013)  # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE (never promotes to TOPMOST)
            if winapi._u32.GetForegroundWindow() == fg0:
                return " (opened behind the user's window: work on it in the background)"
        return f" (it took the screen from the user's {winapi._title(fg0)!r}: could not give it back)"

    @staticmethod
    def _resolve_app_cmd(cmd):
        """Resolve bare executables registered in Windows App Paths (e.g. brave.exe, chrome.exe, msedge.exe,
        winword.exe) that are not on %PATH%, so WMI Win32_Process.Create launches them on the first try."""
        s = cmd.strip()
        if not s or s.startswith('"'):
            return cmd
        parts = s.split(None, 1)
        exe, rest = parts[0], parts[1] if len(parts) > 1 else ""
        if "\\" in exe or "/" in exe or os.path.exists(exe) or shutil.which(exe):
            return cmd
        cands = [exe] if "." in exe else [exe + ".exe", exe]
        if winreg is not None:
            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for name in cands:
                    try:
                        with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}") as k:
                            val, _ = winreg.QueryValueEx(k, None)
                            if val:
                                val = val.strip().strip('"')
                                if os.path.exists(val):
                                    return f'"{val}"' + (f" {rest}" if rest else "")
                    except OSError:
                        pass
        known = {
            "brave.exe": ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            "chrome.exe": ("Google", "Chrome", "Application", "chrome.exe"),
            "msedge.exe": ("Microsoft", "Edge", "Application", "msedge.exe"),
        }
        rel = known.get(cands[0].lower())
        if rel:
            for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
                if base:
                    p = os.path.join(base, *rel)
                    if os.path.exists(p):
                        return f'"{p}"' + (f" {rest}" if rest else "")
        return cmd

    @staticmethod
    def _spawn(cmd, show=None, shell=False):
        """Launch outside our process tree: MCP clients put the server in a kill-on-close job, so
        a plain child app would die (unsaved work included) when the session ends. Never inherit
        our stdio either: under MCP stdio it would corrupt/hold the protocol pipe.
        show: nCmdShow for the app's first window (4 SW_SHOWNOACTIVATE, 7 SW_SHOWMINNOACTIVE); apps may ignore it.
        shell=True lets cmd.exe read a line that is not a program ("start x", "a & b"): only with the user's yes."""
        cmd = Desk._resolve_app_cmd(cmd)
        exe, rest = common.split_program(cmd)
        found = exe if os.path.isfile(exe) else shutil.which(exe)
        if not shell and found and found.lower().endswith((".cmd", ".bat")) and re.search(r"[&|<>^%\r\n]", rest):
            # Windows runs these through cmd.exe, which reads the arguments too, whoever starts them
            raise common.GuardBlocked(f"app({cmd!r}) has shell syntax: ask the user, then run(..., confirm=True)")
        try:  # WMI (WmiPrvSE) creates it in this session, outside any job we are in (nested
            # jobs make CREATE_BREAKAWAY_FROM_JOB silently keep the child in the inner job)
            import win32com.client
            wmi = win32com.client.GetObject("winmgmts:")
            inp = wmi.Get("Win32_Process").Methods_("Create").InParameters.SpawnInstance_()
            inp.CommandLine = cmd
            if show is not None:
                startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
                startup.ShowWindow = show
                inp.ProcessStartupInformation = startup
            if wmi.ExecMethod("Win32_Process", "Create", inp).ReturnValue == 0:
                return
        except Exception:
            pass
        io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        if found and rest and not shell and not found.lower().endswith((".exe", ".com", ".cmd", ".bat")):
            os.startfile(found, "open", rest, "", 1 if show is None else show)  # a script or document, with its program
            return
        if found and not shell:
            if not rest:  # one path and nothing else: cmd.exe opens a document, and asks for a program that needs an admin
                cmd, shell = f'"{found}"', True
            else:
                cmd = f'"{found}" {rest}'
        try:  # what WMI can't run: best effort breakaway
            subprocess.Popen(cmd, shell=shell, **io, creationflags=subprocess.DETACHED_PROCESS
                             | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError:
            try:
                subprocess.Popen(cmd, shell=shell, **io, creationflags=subprocess.DETACHED_PROCESS)
            except FileNotFoundError:
                raise FileNotFoundError(f"no program {exe!r}: give a path, a program on the PATH or an address like "
                                        "ms-settings:display") from None
            except OSError as e:
                if getattr(e, "winerror", 0) != 740 or not found:  # ERROR_ELEVATION_REQUIRED: Windows asks the user
                    raise
                os.startfile(found, "open", rest)

    def sh(self, cmd, timeout=30, confirm=None):
        """confirm is not a value of sh(): run(..., confirm=True) is what the user's yes allows."""
        if not self.confirmed:
            raise common.GuardBlocked("sh() runs shell commands: ask the user, then run(..., confirm=True)")
        utf8 = "try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false } catch {}\n"
        if common._FIRST_STATEMENT.match(cmd):
            utf8 = ""  # PowerShell takes these only as the first statement of a script
        r = subprocess.run(["powershell", "-NoProfile", "-Command", utf8 + cmd], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
        return (common._console_text(r.stdout) + common._console_text(r.stderr)).strip()[:2000]

"""Desk: windows that work off-screen and come back."""
import ctypes, ctypes.wintypes, time

from . import browser, focus, inputs, parking, watchdog, winapi


class ParkingMixin:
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

"""Desk: read the live tree of a window, and find elements in it."""
import ctypes, ctypes.wintypes, os, time

from . import browser, common, inputs, parking, winapi
from .tree import (CONTAINERS, _clip, _fold, _needs_wake, _prune_list, _top_docs, all_nodes, canvas_like, cap_lines,
                   collapse_lists, diff, flatten, is_exact, is_loose, loose_hits, node_line, render, role_name,
                   similar_nodes, stale_reason, trim_browser_chrome)


SHOW_LINES = int(os.environ.get("WINHANDS_SHOW_LINES", "180"))
FIND_LINES = 100  # lines find() prints


class TreeMixin:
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

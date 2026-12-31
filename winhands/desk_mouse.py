"""Desk: bring an element into view, click it and scroll."""
import functools, time

from . import browser, common, inputs, parking, winapi
from .tree import INTERACTIVE, _BTN, _active_nodes, _clip, stale_reason


class MouseMixin:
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

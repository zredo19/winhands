"""Desk: tabs, pages and shortcuts of the browsers that the user has open."""
import ctypes, ctypes.wintypes, json, os, re, time

from . import browser, inputs, parking, winapi
from .tree import _BTN, _clip, _top_docs, all_nodes, flatten, node_line


class BrowserMixin:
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

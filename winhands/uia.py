"""UI Automation: Codex-style window trees, live (the tree as data is in tree.py).

Desk is here with what every action needs: the target window, its locks and the guards. The desk_*.py files hold the
rest of its methods, one file per job, and use the ones here through `self`.

One BuildUpdatedCache call fetches the whole window subtree (TreeScope=Subtree, filtered to
the control view and on-screen elements); pure functions prune, collapse and render it.
Element ids are bound to the latest snapshot of their window: acting on an id re-reads the
live element and fails closed (StaleTarget) if it vanished or changed.
"""
import ctypes, ctypes.wintypes, logging, threading, time

from . import browser, common, inputs, locking, parking, winapi
from .desk_apps import AppsMixin
from .desk_browser import BrowserMixin
from .desk_controls import ControlsMixin
from .desk_mouse import MouseMixin
from .desk_parking import ParkingMixin
from .desk_text import TextMixin
from .desk_tree import TreeMixin
from .parking import recover_ghosts  # noqa: F401  (the watchdog of a session opened with 0.6.1 or older asks for it here)
from .tree import Registry, _clip, _needs_wake, enter_sends, has_send, is_chat, is_gone, risky, route_line, same_element, _active_nodes, all_nodes

logging.getLogger("comtypes").setLevel(logging.WARNING)


class Desk(ParkingMixin, TreeMixin, BrowserMixin, MouseMixin, TextMixin, ControlsMixin, AppsMixin):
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
        self.__dict__["_act_pending"] = bool(val)  # until it is known in which window (server._worked_here)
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

    def _chat_guard(self, w=None, real=False, rec=None):
        """Enter in a chat app sends the message: needs run(..., confirm=True) after asking the user.
        In background virtual mode (not real), Enter goes only to the target window `w` — never block it
        just because the user happens to have Discord/WhatsApp/Teams open in the foreground.
        Never block Win32 file/open/save dialogs (#32770) whose title happens to include the site name.
        rec: the field that gets the Enter, when the call names one."""
        if self.confirmed:
            return
        tgt = self._info(w or self.resolve())
        if not (inputs.virtual and not real) and (fg := self.foreground_info()):
            self._enter_asks(fg["hwnd"], fg["exe"], fg["title"], look=False)  # the user's window: by its name, never read
        if tgt:
            self._enter_asks(tgt["hwnd"], tgt["exe"], tgt["title"], rec)

    def _enter(self, h, w=None, rec=None, real=False):
        """Enter after a text. A page can show its Send button only now that there is one: asked again."""
        if winapi._class_name(h).startswith("Chrome_WidgetWin_"):
            try:
                self._chat_guard(w, real=real, rec=rec)
            except common.GuardBlocked as e:
                raise common.GuardBlocked(f"{e}. The text is already in the field: only key('enter') is missing") from None
        if real:
            inputs.press("enter")
        else:
            inputs.vkey("enter", hwnd=h)

    def _nodes_now(self, h):
        """What window h shows now, without touching the ids of the last snapshot: the page may have changed since."""
        if self.__dict__.get("canvas", {}).get(h) or any(d in winapi._title(h).lower() for d in self.deny):
            return []
        w = self._window(h)
        if w is None:
            return []
        try:
            tree = self._tree(w, self._is_ghost(h))
            if not _needs_wake(tree):
                return _active_nodes(all_nodes(tree))
            self._snap(w)  # a covered browser shows its page only once it is woken
            return _active_nodes(self.flat[h])
        except Exception as err:
            if type(err).__name__ != "COMError":
                raise
            if h in self.flat:
                return _active_nodes(self.flat[h])
            if winapi._class_name(h).startswith("Chrome_WidgetWin_"):
                raise common.GuardBlocked("Enter was not pressed: the page could not be read to tell whether it is a chat. "
                                          "observe() and try again") from None
            return []

    def _plain_boxes(self, h):
        """The editable boxes that a page declares no role for: Chromium calls them groups and only says multiline=true."""
        from uiautomation.uiautomation import _AutomationClient
        ia = _AutomationClient.instance().IUIAutomation
        cr = ia.CreateCacheRequest()
        for p in (common.P_RID, common.P_NAME, common.P_FOCUS, 30001, 30102):  # BoundingRectangle, AriaProperties
            cr.AddProperty(p)
        found = self._window(h).Element.FindAllBuildCache(4, ia.CreateAndCondition(  # descendants
            ia.CreatePropertyCondition(common.P_TYPE, 50026), ia.CreatePropertyCondition(30009, True)), cr)  # focusable groups
        out = []
        for k in range(found.Length):
            e = found.GetElement(k)
            if "multiline=true" in (e.GetCachedPropertyValue(30102) or ""):
                r = e.CachedBoundingRectangle
                out.append({"rid": tuple(e.GetCachedPropertyValue(common.P_RID) or ()), "role": "edit", "name": e.CachedName or "",
                            "rect": (r.left, r.top, r.right, r.bottom), "focused": bool(e.CachedHasKeyboardFocus)})
        return out

    def _in_chat_box(self, h, rec=None):
        """Does Enter in window h go to a box that looks like a chat's?"""
        nodes = self._nodes_now(h)
        if not has_send(nodes):
            return False
        if winapi._class_name(h).startswith("Chrome_WidgetWin_"):
            try:
                nodes = nodes + self._plain_boxes(h)
            except Exception as err:
                if type(err).__name__ != "COMError":
                    raise
        return enter_sends(nodes, rec)

    def _enter_asks(self, h, exe, title, rec=None, look=True):
        if winapi._class_name(h) != "#32770" and (is_chat(exe, title) or look and self._in_chat_box(h, rec)):
            raise common.GuardBlocked(f"Enter would go to chat app {title!r} ({exe}): "
                               "ask the user, then run(..., confirm=True)")

    def enter_guard(self, h):
        """_chat_guard for the helpers that send keys to a window without naming an element (press, vkey, vtext...)."""
        if h and not self.confirmed:
            h = winapi._u32.GetAncestor(h, 2) or h  # GA_ROOT
            self._enter_asks(h, winapi._exe(winapi._pid(h)), winapi._title(h))

    def _break_guard(self, text, w=None, real=False, rec=None):
        """A line break that is typed is an Enter: in a chat app it sends what came before it."""
        if "\n" in text or "\r" in text:
            self._chat_guard(w, real=real, **({"rec": rec} if rec is not None else {}))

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

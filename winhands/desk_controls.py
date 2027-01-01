"""Desk: lists, values, menus, dialogs and the patterns of a control."""
import ctypes, ctypes.wintypes, os, re, time

from . import clipboard, common, focus, inputs, parking, winapi
from .tree import _clip, _squash, all_nodes, risky


class ControlsMixin:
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
        self.lock_window(h)
        if not winapi._mu.PostMessageW(h, 0x0111, item_id, 0):  # WM_COMMAND, as the menu itself would send
            raise RuntimeError(f"could not post the menu command to window {h}")
        return clipboard._menu_text(label)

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

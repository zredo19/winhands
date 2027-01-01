"""Desk: put the cursor in a field, type, copy and paste."""
import ctypes, ctypes.wintypes, re, time

from . import clipboard, common, inputs, winapi
from .tree import (INTERACTIVE, UIA_VALUE_CAP, _active_nodes, _bare_url, _clip, _squash, all_nodes, completed,
                   field_holds, is_address_bar, reformatted, shows_part_of)

TWICE_SETTLE = 1.0  # s the text stays on the clipboard once it is read, after two Ctrl+V


class TextMixin:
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

    @staticmethod
    def _give_back(prev, ours, h):
        end_back = time.monotonic() + 2.0
        for attempt in range(3):  # _clip_restore already retries OpenClipboard for up to 2 s
            try:
                clipboard._clip_give_back(prev, ours, h)
                return
            except Exception:
                if attempt == 2 or time.monotonic() >= end_back:
                    return
                time.sleep(0.02)

    def _holds_all(self, h, text):
        """Compare the whole text of the focused editor (the accessible value stops at 500 characters: old text left
        below went unseen). True / False / None when it does not let us copy. Leaves the cursor at the end."""
        want, seen = _squash(text), None
        lf = inputs._one_break(text)
        ours = {text, lf, lf.replace("\n", "\r\n")}
        with clipboard._clip_lock(stop=self.stop):
            prev = clipboard._clip_save()
            try:
                for wait in (0.10, 0.4, 0.9):  # a busy editor selects late: copying too early only gives one line
                    try:
                        got = self.copy(hwnd=h, _wait=wait, _reply_wait=1.5, _own_clip=False, _ours=ours)
                    except TypeError:
                        got = self.copy(hwnd=h, _wait=wait)
                    if got:
                        ours.add(got)
                        seen = _squash(got) == want
                        if seen:
                            break
            finally:
                self._give_back(prev, ours, h)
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

    def copy(self, id=None, name=None, role=None, hwnd=None, _wait=0.05, _reply_wait=0.55, _own_clip=True, _ours=None):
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
        import contextlib
        lock = clipboard._clip_lock(stop=self.stop) if _own_clip else contextlib.nullcontext()
        with lock:
            prev = clipboard._clip_save() if _own_clip else None
            sentinel = f"__WINHANDS_COPY_{time.monotonic_ns()}__"
            ours = _ours if _ours is not None else set()
            ours.add(sentinel)  # any other text found at the end was copied by the user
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
                if used and _own_clip:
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
                end = time.monotonic() + _reply_wait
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
                if _own_clip:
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
        h, rec, live, clicked = hwnd, None, None, None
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
                    clicked = (cx, cy)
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
        edit = ((inputs.plain_edit_at(h, clicked) if clicked else inputs.plain_edit_at(h))
                if inputs.virtual and not is_chr else 0)
        if edit:
            if clicked and not inputs._drain(edit, 3):
                raise inputs.InputNotDelivered("the app is too busy: nothing was written")
            inputs.edit_insert(edit, str(text), replace)
            return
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
                got_read = twice = False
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
                        twice = True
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
                if twice:  # the read can be of the first Ctrl+V, only late: the second one comes after it, in a field
                    time.sleep(TWICE_SETTLE)  # that was emptied again, and must not find the user's old clipboard
            finally:
                self._give_back(prev, {str(text)}, h)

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
    def _needs_paste(text):
        """True when Chromium text entry should use atomic Ctrl+V paste instead of WM_CHAR:
        non-BMP chars (emojis would split into unpaired UTF-16 surrogates), newlines, or longer captions
        that Lexical/Draft.js/WhatsApp/Meta Business Suite rich-text editors drop under raw WM_CHAR."""
        return "\n" in text or "\r" in text or len(text) > 20 or any(ord(c) > 0xFFFF for c in text)

    def type(self, text, id=None, name=None, role=None, enter=False, real=False):
        """With a target: SetValue if settable (instant, background) else background virtual click + WM_CHAR/paste.
        Without: background virtual keystrokes into the target window (real=True forces foreground + SendInput).
        enter=True in a chat (CHAT_APPS, or a box with a Send button) needs confirm=True: Enter sends the message."""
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
            self._chat_guard(w, real=real, rec=rec)  # before anything is typed or set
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
                            self._enter(h, w, rec)
                        else:
                            self._front(w)
                            self._enter(h, w, rec, real=True)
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
                        self._enter(h, w, rec)
                        if ctl_ab is not None:
                            time.sleep(0.12)
                            try:
                                if (want and ctl_ab.HasKeyboardFocus
                                        and _bare_url(ctl_ab.GetValuePattern().Value or "") == _bare_url(want)):
                                    self._enter(h, w, rec)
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
                    self._break_guard(text, w, rec=rec)
                    inputs.vclick_at(cx, cy, hwnd=h)
                    time.sleep(0.04)
                    inputs.vtext(text, hwnd=h)
                taken = before is not None and self._check_typed(rec, text, before, enter, seen)
                if enter and taken:  # Enter would go to what the page shows next
                    return "The page took the text by itself and emptied the field: Enter was not pressed"
                if enter:
                    time.sleep(0.04)
                    self._enter(h, w, rec)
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
                self._enter(h, w, rec)
            return
        self._break_guard(text, w, real=True)
        self._front(w)
        inputs.text(text)
        if enter:
            self._enter((w or self.resolve()).NativeWindowHandle, w, rec, real=True)

    def key(self, spec, times=1, real=False):
        """Shortcut or key into the target window: key('ctrl+s'), key('enter', times=3). Works in background
        by default (real=True forces foreground + scan codes).
        Enter / ctrl+enter in a chat (CHAT_APPS, or a box with a Send button) needs confirm=True: it sends the message."""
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

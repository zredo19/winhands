"""Which tab of a browser window winhands works in. The overlay follows a window, and a browser window shows one tab
at a time: when the user switches to another tab, the badge must not sit on top of it."""
import threading
import time

POLL = 0.2         # s between looks at the window title (free: Windows keeps it)
RECHECK = 1.0      # s between looks at the selected tab of the window in front (~40 ms: two tabs may share a title)
USER_ACTIVE = 1.5  # s since the last input of the user, in that window, for a tab change to be theirs


def selected_tab(h, limit=400):
    """Runtime id of the selected tab in the tab strip of browser window h, else None. Never looks inside the page."""
    from uiautomation.uiautomation import _AutomationClient
    ia = _AutomationClient.instance().IUIAutomation
    cr = ia.CreateCacheRequest()
    for p in (30000, 30003, 30079):  # RuntimeId, ControlType, SelectionItem.IsSelected
        cr.AddProperty(p)
    cr.TreeScope, cr.TreeFilter = 3, ia.ControlViewCondition  # the element and its children
    queue, n = [ia.ElementFromHandleBuildCache(h, cr)], 0
    while queue and n < limit:
        el = queue.pop(0)
        if n:
            el = el.BuildUpdatedCache(cr)
        n += 1
        kids = el.GetCachedChildren()
        for i in range(kids.Length if kids else 0):
            kid = kids.GetElement(i)
            kind = kid.GetCachedPropertyValue(30003)
            if kind == 50019:                                 # TabItem
                if kid.GetCachedPropertyValue(30079) is True:
                    return tuple(kid.GetCachedPropertyValue(30000))
            elif kind != 50030:                               # Document: the page, with tabs of its own
                queue.append(kid)
    return None


class TabWatch:
    """mark(h) says winhands acts on window h now, so its tab is the one selected there. shown(h) answers whether that
    tab is still the one in view. A change of tab is the user's when they are using that window, or when winhands is
    not working; the others are winhands' own (it opened or closed a tab)."""

    def __init__(self, title, front, idle, working, active, on_change=lambda: None, tab_of=selected_tab):
        self.title, self.front, self.idle, self.working = title, front, idle, working
        self.active, self.on_change, self.tab_of = active, on_change, tab_of
        self.hwnd, self.key, self.other, self.last_title, self.t_check = 0, None, None, None, 0.0
        self.hidden, self.pending = False, False
        self._wake, self._thread, self._lock = threading.Event(), None, threading.Lock()

    def mark(self, h):
        """h: a browser window, or 0 for any other target."""
        with self._lock:
            if h != self.hwnd:
                self.key = self.other = None
            self.hwnd, self.hidden, self.pending = h or 0, False, bool(h)
            if h and self._thread is None:
                self._thread = threading.Thread(target=self._loop, daemon=True, name="winhands-tabs")
                self._thread.start()
        self._wake.set()

    def shown(self, h):
        return not (self.hidden and h == self.hwnd)

    def _read(self, h):
        try:
            return self.tab_of(h)
        except Exception:
            return None  # closed or busy: the badge stays

    def step(self, now=None):
        """One look. Returns True when what shown() answers changed."""
        now = time.monotonic() if now is None else now
        with self._lock:
            h, first, was = self.hwnd, self.pending, self.hidden
            self.pending = False
        if not h:
            return False
        title = self.title(h)
        if first and self.key and not self.other and title == self.last_title and now - self.t_check < RECHECK:
            self.pending = True  # a drag marks it at every step: one read a second is enough
            return False
        if not first and title == self.last_title and (self.front() != h or now - self.t_check < RECHECK):
            return False
        key = self._read(h)
        theirs = self.front() == h and self.idle() < USER_ACTIVE
        with self._lock:
            if h != self.hwnd or self.pending:
                return False  # winhands acted meanwhile: look again
            self.last_title, self.t_check = title, now
            if first or self.key is None:
                self.key, self.other, self.hidden = key, None, False
            elif key is None or key == self.key:
                self.other, self.hidden = (None, False) if key else (self.other, self.hidden)
            elif self.working() and not theirs and key != self.other:
                self.key, self.other, self.hidden = key, None, False
            else:
                self.other, self.hidden = key, True
            return self.hidden != was

    def _loop(self):
        while True:
            busy = bool(self.hwnd) and self.active()
            self._wake.wait(POLL if busy else None if not self.hwnd else 1.0)
            self._wake.clear()
            try:
                if self.active() and self.step():
                    self.on_change()
            except Exception:
                pass

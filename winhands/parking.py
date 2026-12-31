"""Windows that work off-screen: where they are parked, what keeps them drawn, and the journal that brings them back."""
import ctypes, ctypes.wintypes, json, os, threading, time

from . import inputs, locking, winapi

_W = ctypes.wintypes

_OCC_WM_POKE = 0x0401
_OCC_WM_HIDE = 0x0402
_OCC_WM_STOP = 0x0403
_OCC_WM_CYCLE = 0x0404
_OCC_CLS_LOCK = threading.Lock()
_OCC_CLS_REGISTERED = False
_OCC_DEF_PROC = winapi._WNDPROC(lambda h, m, w, l: winapi._mu.DefWindowProcW(h, m, w, l))
_OCC_THUMB_CLASSES = frozenset({"TaskListThumbnailWnd", "MultitaskingViewFrame"})


class OcclusionKeeper:
    """Keep occluded and off-screen Chromium/Electron windows rendering at full framerate without browser flags,
    restarts, topmost hacks, or visible screen pixels.

    Chromium's NativeWindowOcclusionTrackerWin listens for EVENT_OBJECT_SHOW/HIDE on TaskListThumbnailWnd
    (and MultitaskingViewFrame) to keep non-iconic windows VISIBLE during taskbar/Alt+Tab thumbnail previews.
    We keep a 0x0 WS_CHILD window of class 'TaskListThumbnailWnd' inside an invisible HWND_MESSAGE host
    (invisible to FindWindowW, EnumWindows, DWM, Explorer, games, and screenshots) and emit NotifyWinEvent
    only while winhands is actively driving a background or minimized browser. When winhands finishes or goes
    idle, release() emits EVENT_OBJECT_HIDE so Chromium immediately resumes normal power-saving occlusion."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = False
        self._host = 0
        self._sentinel = 0
        self._tid = 0
        self._gen = 0
        self._cycle_follow = 0
        self._thread = None
        self._ready = threading.Event()
        self._wp = winapi._WNDPROC(self._wndproc)
        self._hp = winapi._WINEVENTPROC(self._on_hide)

    @property
    def active(self):
        return bool(self._active and self._sentinel)

    def _ensure_started(self):
        with self._lock:
            t = self._thread
            if t and t.is_alive():
                ready = self._ready
            else:
                self._gen += 1
                gen = self._gen
                ready = threading.Event()
                self._ready = ready
                t = threading.Thread(target=self._loop, args=(gen, ready), daemon=True, name="winhands-occ")
                self._thread = t
                t.start()
        ready.wait(2.0)
        with self._lock:
            return bool(self._sentinel and self._host)

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == _OCC_WM_POKE:
            if hwnd == self._host and self._active and self._sentinel:
                winapi._mu.KillTimer(hwnd, 2)
                self._cycle_follow = 0
                winapi._mu.NotifyWinEvent(0x8002, self._sentinel, 0, 0)  # EVENT_OBJECT_SHOW, OBJID_WINDOW
                if wp:
                    winapi._mu.SetTimer(hwnd, 1, int(wp), None)
            return 0
        if msg == _OCC_WM_CYCLE:
            # Force a genuine OCCLUDED -> VISIBLE transition in Chromium even when showing_thumbnails_ is already true:
            # emit HIDE first, wait gap_ms (wp), then timer 1 emits SHOW and schedules follow-up timer 2 (lp).
            winapi._mu.KillTimer(hwnd, 1)
            winapi._mu.KillTimer(hwnd, 2)
            if hwnd == self._host and self._active and self._sentinel:
                self._cycle_follow = int(lp) if lp else 0
                winapi._mu.NotifyWinEvent(0x8003, self._sentinel, 0, 0)
                winapi._mu.SetTimer(hwnd, 1, max(16, int(wp) if wp else 45), None)
            return 0
        if msg == _OCC_WM_HIDE:
            winapi._mu.KillTimer(hwnd, 1)
            winapi._mu.KillTimer(hwnd, 2)
            if hwnd == self._host:
                self._cycle_follow = 0
            s = lp or (self._sentinel if hwnd == self._host else 0)
            if s and not self._active:
                winapi._mu.NotifyWinEvent(0x8003, s, 0, 0)  # EVENT_OBJECT_HIDE, OBJID_WINDOW
            return 0
        if msg == _OCC_WM_STOP:
            winapi._mu.KillTimer(hwnd, 1)
            winapi._mu.KillTimer(hwnd, 2)
            if hwnd == self._host:
                self._cycle_follow = 0
            s = lp or (self._sentinel if hwnd == self._host else 0)
            if wp and s and not self._active:
                winapi._mu.NotifyWinEvent(0x8003, s, 0, 0)
            winapi._mu.PostQuitMessage(0)
            return 0
        if msg == 0x0113 and wp in (1, 2):  # WM_TIMER follow-up / cycle re-show
            winapi._mu.KillTimer(hwnd, int(wp))
            if hwnd == self._host and self._active and self._sentinel:
                winapi._mu.NotifyWinEvent(0x8002, self._sentinel, 0, 0)
                if wp == 1 and self._cycle_follow:
                    fl = self._cycle_follow
                    self._cycle_follow = 0
                    winapi._mu.SetTimer(hwnd, 2, fl, None)
            return 0
        return winapi._mu.DefWindowProcW(hwnd, msg, wp, lp)

    def _on_hide(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if not self._active or not hwnd or id_object != 0 or id_child != 0:
            return
        try:
            s, h = self._sentinel, self._host
            if winapi._mu_class_name(hwnd) in _OCC_THUMB_CLASSES and s and h:
                # Explorer hid its taskbar/Alt+Tab preview (or a peer session finished): immediately re-show
                # and schedule one 50ms follow-up in case our SHOW raced ahead of the HIDE in Chromium.
                winapi._mu.NotifyWinEvent(0x8002, s, 0, 0)
                winapi._mu.SetTimer(h, 1, 50, None)
        except Exception:
            pass

    def _loop(self, gen, ready):
        global _OCC_CLS_REGISTERED
        hook = 0
        host = 0
        sentinel = 0
        published = False
        host_cls = f"winhands-occ-host-{os.getpid()}-{id(self)}-{gen}"
        inst = 0
        host_reg = False
        try:
            inst = winapi._mk.GetModuleHandleW(None)
            msg = ctypes.wintypes.MSG()
            winapi._mu.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # ensure thread message queue exists before publishing tid
            tid = winapi._mk.GetCurrentThreadId()
            with _OCC_CLS_LOCK:
                if not _OCC_CLS_REGISTERED:
                    wc_thumb = winapi._WNDCLASS(lpfnWndProc=_OCC_DEF_PROC, hInstance=inst, lpszClassName="TaskListThumbnailWnd")
                    atom = winapi._mu.RegisterClassW(ctypes.byref(wc_thumb))
                    if atom or ctypes.get_last_error() == 1410:  # ERROR_CLASS_ALREADY_EXISTS
                        _OCC_CLS_REGISTERED = True
            wc_host = winapi._WNDCLASS(lpfnWndProc=self._wp, hInstance=inst, lpszClassName=host_cls)
            if _OCC_CLS_REGISTERED and (winapi._mu.RegisterClassW(ctypes.byref(wc_host)) or ctypes.get_last_error() == 1410):
                host_reg = True
                host = winapi._mu.CreateWindowExW(
                    0, host_cls, None, 0, 0, 0, 0, 0, _W.HWND(-3), None, inst, None
                ) or 0
                if host:
                    sentinel = winapi._mu.CreateWindowExW(
                        0, "TaskListThumbnailWnd", None, 0x40000000, 0, 0, 0, 0, host, None, inst, None
                    ) or 0
                if sentinel:
                    # WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS (0x0002): never fires on our own HIDE
                    hook = winapi._mu.SetWinEventHook(0x8003, 0x8003, None, self._hp, 0, 0, 0x0002) or 0
                    with self._lock:
                        if self._gen == gen:
                            self._host, self._sentinel, self._tid = host, sentinel, tid
                            published = True
        except Exception:
            if hook:
                winapi._mu.UnhookWinEvent(hook)
                hook = 0
            if sentinel:
                winapi._mu.DestroyWindow(sentinel)
                sentinel = 0
            if host:
                winapi._mu.DestroyWindow(host)
                host = 0
        finally:
            ready.set()
        if not sentinel or not published:
            if hook:
                winapi._mu.UnhookWinEvent(hook)
            if sentinel:
                winapi._mu.DestroyWindow(sentinel)
            if host:
                winapi._mu.DestroyWindow(host)
            if host_reg and inst:
                winapi._mu.UnregisterClassW(host_cls, inst)
            return
        try:
            while winapi._mu.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                winapi._mu.TranslateMessage(ctypes.byref(msg))
                winapi._mu.DispatchMessageW(ctypes.byref(msg))
        finally:
            if hook:
                winapi._mu.UnhookWinEvent(hook)
            if sentinel:
                winapi._mu.DestroyWindow(sentinel)
            if host:
                winapi._mu.DestroyWindow(host)
            with self._lock:
                if self._gen == gen:
                    self._sentinel = self._host = self._tid = 0
            if host_reg and inst:
                winapi._mu.UnregisterClassW(host_cls, inst)

    @staticmethod
    def _lease_path():
        return winapi._GHOST_DIR / f"occ-{os.getpid()}.lease"

    def _write_lease(self):
        try:
            winapi._GHOST_DIR.mkdir(parents=True, exist_ok=True)
            self._lease_path().write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass

    def _drop_lease(self):
        try:
            self._lease_path().unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _other_occ_active():
        """True when another live winhands process currently holds an active OcclusionKeeper lease."""
        try:
            if not winapi._GHOST_DIR.is_dir():
                return False
            me = os.getpid()
            for f in winapi._GHOST_DIR.glob("occ-*.lease"):
                try:
                    pid = int(f.stem.split("-", 1)[1])
                except ValueError:
                    continue
                if pid == me:
                    continue
                if winapi._alive_pid(pid):
                    return True
                f.unlink(missing_ok=True)
        except OSError:
            pass
        return False

    def acquire(self, pulse=True, follow_ms=80):
        """Ensure sentinel exists and mark occlusion-suppression active. Emits EVENT_OBJECT_SHOW when pulse=True."""
        if not self._ensure_started():
            return False
        with self._lock:
            if not (self._host and self._sentinel):
                return False
            self._active = True
            self._write_lease()
            if pulse:
                winapi._mu.PostMessageW(self._host, _OCC_WM_POKE, int(max(0, follow_ms)), 0)
        return True

    def poke(self, follow_ms=0):
        """Lightweight re-emit of EVENT_OBJECT_SHOW while active (<0.1ms)."""
        with self._lock:
            if not self._active or not self._host:
                return False
            winapi._mu.PostMessageW(self._host, _OCC_WM_POKE, int(max(0, follow_ms)), 0)
            return True

    def cycle(self, gap_ms=45, follow_ms=100):
        """Emit EVENT_OBJECT_HIDE -> gap_ms -> EVENT_OBJECT_SHOW so Chromium performs a genuine
        OCCLUDED -> VISIBLE transition (flushing stale OOPIF/AX trees even when already awake)."""
        if not self._ensure_started():
            return False
        with self._lock:
            if not (self._host and self._sentinel):
                return False
            self._active = True
            self._write_lease()
            winapi._mu.PostMessageW(self._host, _OCC_WM_CYCLE, int(max(16, gap_ms)), int(max(0, follow_ms)))
            return True

    def release(self):
        """Stop keeping occluded windows awake and emit EVENT_OBJECT_HIDE only when no other live winhands
        session holds an active OcclusionKeeper lease."""
        with self._lock:
            was = self._active
            self._active = False
            self._drop_lease()
            if was and self._host and not self._other_occ_active():
                winapi._mu.PostMessageW(self._host, _OCC_WM_HIDE, 0, self._sentinel)

    def stop(self):
        """Release occlusion suppression and cleanly destroy the sentinel window and hook thread."""
        was = False
        t = None
        for _ in range(3):
            with self._lock:
                was = was or self._active
                self._active = False
                self._drop_lease()
                t_cur = self._thread
                ready = self._ready
                if t_cur is t or not (t_cur and t_cur.is_alive()) or t_cur is threading.current_thread():
                    host = self._host
                    sentinel = self._sentinel
                    tid = self._tid
                    self._gen += 1
                    self._cycle_follow = 0
                    self._thread = None
                    self._host = self._sentinel = self._tid = 0
                    emit_hide = bool(was and not self._other_occ_active())
                    if host:
                        winapi._mu.PostMessageW(host, _OCC_WM_STOP, 1 if emit_hide else 0, sentinel)
                    elif tid:
                        winapi._mu.PostThreadMessageW(tid, 0x0012, 0, 0)
                    t = t_cur
                    break
                t = t_cur
            ready.wait(1.0)
        else:
            with self._lock:
                was = was or self._active
                self._active = False
                self._drop_lease()
                t = self._thread
                host = self._host
                sentinel = self._sentinel
                tid = self._tid
                self._gen += 1
                self._cycle_follow = 0
                self._thread = None
                self._host = self._sentinel = self._tid = 0
                emit_hide = bool(was and not self._other_occ_active())
                if host:
                    winapi._mu.PostMessageW(host, _OCC_WM_STOP, 1 if emit_hide else 0, sentinel)
                elif tid:
                    winapi._mu.PostThreadMessageW(tid, 0x0012, 0, 0)
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(1.5)


# ---------- dialogs of parked windows: keep them off the user's screen ----------

class DialogParker:
    """Windows puts every new dialog on a visible monitor, so a dialog opened by a parked window (Guardar como,
    a message box) pops up on the user's screen. While there are parked windows, an out-of-context WinEvent hook
    (EVENT_OBJECT_SHOW: no input hook, no DLL) hands each shown top-level window to on_show, which moves the
    dialogs of parked owners off-screen next to them. watch(pid) also follows the moves of one app's windows:
    Chromium puts its bubbles back on a visible monitor whenever it lays them out again."""

    def __init__(self, on_show, on_create=None, on_move=None):
        self.on_show, self.on_create, self.thread, self.tid = on_show, on_create, None, None
        self.on_move, self.watched = on_move, set()
        self.ready = threading.Event()
        self._proc = winapi._WINEVENTPROC(self._event)  # kept alive: the hook calls it from its own thread
        self._si = None

    def _event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if hwnd and id_object == 0 and id_child == 0:  # OBJID_WINDOW: the window itself
            fn = {0x8002: self.on_show, 0x8000: self.on_create, 0x800B: self.on_move}.get(event)
            try:
                if fn:
                    fn(hwnd)
            except Exception:
                pass

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def start(self):
        if self.running():
            return
        self.ready.clear()
        # the hook runs Python: let it in within 1 ms while the main thread walks a11y trees (default 5 ms),
        # so a new dialog is faded/parked before the screen shows a frame of it
        winapi._fast_gil(True)
        self._si = True
        self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-dialogs")
        self.thread.start()
        self.ready.wait(1)

    def watch(self, pid):
        if pid and pid not in self.watched and self.running() and self.tid:
            self.watched.add(pid)
            winapi._mu.PostThreadMessageW(self.tid, 0x8001, pid, 0)  # WM_APP + 1: the hook belongs to its thread

    def stop(self):
        if self.running() and self.tid:
            winapi._mu.PostThreadMessageW(self.tid, 0x0012, 0, 0)  # WM_QUIT
            self.thread.join(1)
        self.thread = self.tid = None
        self.watched = set()
        if self._si:
            winapi._fast_gil(False)
            self._si = None

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        winapi._u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create the queue before tid is published
        self.tid = winapi._mk.GetCurrentThreadId()
        hooks = [winapi._mu.SetWinEventHook(0x8000, 0x8002, None, self._proc, 0, 0, 0x0002)]  # CREATE..SHOW; OUTOFCONTEXT|SKIPOWN
        self.ready.set()
        try:
            while winapi._u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if not msg.hWnd and msg.message == 0x8001:  # watch(pid): EVENT_OBJECT_LOCATIONCHANGE of that process
                    hooks.append(winapi._mu.SetWinEventHook(0x800B, 0x800B, None, self._proc, msg.wParam, 0, 0x0002))
                    continue
                winapi._u32.TranslateMessage(ctypes.byref(msg))
                winapi._u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hook in hooks:
                if hook:
                    winapi._mu.UnhookWinEvent(hook)


def _ghost_candidates(w, h_px):
    """Candidate 1px virtual-desktop edge positions -> [(px, py, 1px_strip), ...]."""
    gx, gy, _ = winapi._virtual_edge()
    vx0, vy0, vx1, vy1 = winapi._virtual_bounds()
    lx = vx0 - w + 1
    by = max(vy0, vy1 - h_px)
    candidates = [
        (gx, gy, (gx, gy, gx + 1, gy + h_px)),
        (lx, vy0, (vx0, vy0, vx0 + 1, vy0 + h_px)),
    ]
    if by != gy:
        candidates.append((gx, by, (gx, by, gx + 1, by + h_px)))
    if by != vy0:
        candidates.append((lx, by, (vx0, by, vx0 + 1, by + h_px)))
    return candidates


def _ghost_edge(w, h_px, skip_hwnd=0):
    """Pick a 1px virtual-desktop edge (gx, gy) for a Chromium ghost at HWND_BOTTOM that is not covered by any
    other window on the desktop (including full-monitor windows currently below skip_hwnd, e.g. TextInputHost).
    Tries right-top, left-top, then bottom-aligned right/left edges."""
    candidates = _ghost_candidates(w, h_px)
    th = -skip_hwnd if skip_hwnd else 0
    for px, py, strip in candidates:
        if not winapi._rect_covered(strip, target_hwnd=th):
            return px, py
    return candidates[0][0], candidates[0][1]


_GHOST_EDGE_ORIG = _ghost_edge


def _pick_ghost_slot(w, h_px, h=0):
    """Pick (gx, gy, z_after, uncovered) for parking a Chromium ghost using a single _top_hwnds() snapshot.
    Prefers an uncovered 1px edge at HWND_BOTTOM (z_after=1). If every monitor edge is covered below fg
    (e.g. single-monitor desktop with a full-screen background host like TextInputHost behind maximized fg),
    slots right behind fg (z_after=fg) at an edge whose 1px strip is uncovered by fg — keeping 0 visible DWM
    frame pixels on screen (8px invisible resize border sits off-screen) while Chromium stays VISIBLE.
    Never promotes windows to HWND_TOPMOST (single-monitor maximized/fullscreen cases use OcclusionKeeper)."""
    th = -h if h else 0
    if _ghost_edge is _GHOST_EDGE_ORIG and winapi._rect_covered is winapi._RECT_COVERED_ORIG:
        try:
            hwnds = winapi._top_hwnds()
        except Exception:
            hwnds = []
        candidates = _ghost_candidates(w, h_px)
        for px, py, strip in candidates:
            if not winapi._rect_covered(strip, target_hwnd=th, hwnds=hwnds):
                return px, py, 1, True
        fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
        if fg and fg != h and _user_window(fg):
            for px, py, strip in candidates:
                if not winapi._rect_covered(strip, target_hwnd=th, stop_after=fg, hwnds=hwnds):
                    return px, py, fg, True
        return candidates[0][0], candidates[0][1], 1, False
    vx0, _, _, _ = winapi._virtual_bounds()
    gx, gy = _ghost_edge(w, h_px, skip_hwnd=h)
    edge_x = vx0 if gx < vx0 else gx
    if not winapi._rect_covered((edge_x, gy, edge_x + 1, gy + h_px), target_hwnd=th):
        return gx, gy, 1, True
    fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
    if fg and fg != h and _user_window(fg):
        for px, py, strip in _ghost_candidates(w, h_px):
            try:
                cov = winapi._rect_covered(strip, target_hwnd=th, stop_after=fg)
            except TypeError:
                cov = winapi._rect_covered(strip, target_hwnd=th)
            if not cov:
                return px, py, fg, True
    return gx, gy, 1, False


def _owned_offscreen(owner):
    """Top-level windows owned by `owner` that sit parked off-screen."""
    out = []

    @winapi._ENUM_PROC
    def cb(h, _):
        r = ctypes.wintypes.RECT()
        if h != owner and winapi._root_owner(h) == owner and winapi._u32.GetWindowRect(h, ctypes.byref(r)) and winapi._is_parked_rect(r, h):
            out.append(h)
        return True
    winapi._u32.EnumWindows(cb, 0)
    return out


def _parked_far(h):
    """True when window `h` sits at one of the far off-screen Ghost Mode slots, whichever session parked it."""
    r = ctypes.wintypes.RECT()
    if not h or not getattr(winapi._u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r)):
        return False
    return -30000 < r.left <= -10000


def _is_stray(h):
    """A browser window that only shows a sliver at the side of a monitor. Chromium opens a new window beside the last
    one it used; when that one is parked off-screen the new one ends up here, and nobody parked it."""
    r = ctypes.wintypes.RECT()
    if (winapi._u32.IsIconic(h) or not winapi._u32.IsWindowVisible(h) or not winapi._u32.GetWindowRect(h, ctypes.byref(r))
            or r.right - r.left < 240 or winapi._is_parked_rect(r, h)):
        return False
    ax0, _, ax1, _ = winapi._screen_area((r.left, r.top, r.right, r.bottom))
    return min(r.right, ax1) - max(r.left, ax0) < 120


def _sane_placement(wp):
    """Make sure a saved placement brings the window back where the user can see it. A window minimized while it was
    parked keeps an off-screen "normal" position, which Chromium clamps to a sliver on the left edge: saving that as
    the original position left the user with a window they could not see. Changes and returns `wp`."""
    n = wp.rcNorm
    if winapi._on_screen((n.left, n.top, n.right, n.bottom)):
        return wp
    ax0, ay0, ax1, ay1 = winapi._screen_area((0, 0, 1, 1))  # primary monitor
    aw, ah, w, h = ax1 - ax0, ay1 - ay0, n.right - n.left, n.bottom - n.top
    if w >= aw * 0.8 and h >= ah * 0.8:  # as big as the screen: it was maximized
        w, h = int(aw * 0.8), int(ah * 0.8)
        wp.flags |= 2  # WPF_RESTORETOMAXIMIZED
        if wp.showCmd == 1:
            wp.showCmd = 3
    w, h = min(w, aw), min(h, ah)
    x, y = ax0 + (aw - w) // 2, ay0 + (ah - h) // 2
    wp.rcNorm = ctypes.wintypes.RECT(x, y, x + w, y + h)
    return wp


# ---------- ghost journal: windows a killed winhands left off-screen get their place back ----------

def _ghost_file(pid=None):
    return winapi._GHOST_DIR / f"ghosts-{pid or os.getpid()}.json"


def _wp_row(wp):
    return [wp.flags, wp.showCmd, wp.ptMin.x, wp.ptMin.y, wp.ptMax.x, wp.ptMax.y,
            wp.rcNorm.left, wp.rcNorm.top, wp.rcNorm.right, wp.rcNorm.bottom]


class GhostBook(dict):
    """hwnd -> original WINDOWPLACEMENT of the windows parked off-screen, mirrored to a file per process: if this
    server dies mid-run (session closed, crash), the next winhands puts those windows back (recover_ghosts)."""

    def _save(self):
        try:
            if self:
                winapi._GHOST_DIR.mkdir(parents=True, exist_ok=True)
                _ghost_file().write_text(json.dumps({str(h): _wp_row(wp) for h, wp in self.items()
                                                     if isinstance(wp, winapi._WP)}), encoding="utf-8")
            else:
                _ghost_file().unlink(missing_ok=True)
        except OSError:
            pass  # the journal is a safety net: never break an action over it

    def __setitem__(self, h, wp):
        super().__setitem__(h, wp)
        self._save()

    def setdefault(self, h, wp=None):
        if h not in self:
            self[h] = wp
        return self[h]

    def __delitem__(self, h):
        super().__delitem__(h)
        self._save()

    def pop(self, h, *default):
        had = h in self
        out = super().pop(h, *default)
        if had:
            self._save()
        return out


def _journal_placement(h):
    """Original placement of a window that another winhands session parked, from that session's journal, else None."""
    P = ctypes.wintypes.POINT
    try:
        files = [f for f in winapi._GHOST_DIR.glob("ghosts-*.json") if f != _ghost_file()]
    except OSError:
        return None
    for f in files:
        try:
            v = json.loads(f.read_text(encoding="utf-8")).get(str(int(h)))
            if v:
                return winapi._WP(ctypes.sizeof(winapi._WP), v[0], v[1], P(v[2], v[3]), P(v[4], v[5]), ctypes.wintypes.RECT(*v[6:10]))
        except (OSError, ValueError, AttributeError, IndexError, TypeError):
            continue
    return None


def free_children():
    """Windows that a dead winhands left marked as child windows (inputs._as_child) are normal ones again: marked, they
    cannot come to the front."""
    @winapi._ENUM_PROC
    def cb(h, _):
        pid = winapi._mu.GetPropW(h, inputs.MARKED)
        if pid and not winapi._alive_pid(pid):
            winapi._u32.SetWindowLongW(h, -16, winapi._u32.GetWindowLongW(h, -16) & ~0x40000000)
            winapi._mu.RemovePropW(h, inputs.MARKED)
        return True
    try:
        winapi._u32.EnumWindows(cb, 0)
    except Exception:
        pass  # the parked windows matter more


def _left_away(h):
    """Did a parked window stay off-screen or as a sliver at the side of a monitor, or will it open there? One that was
    minimized while it was parked does: Windows took the parking place for its normal one."""
    if winapi._u32.IsIconic(h):
        wp = winapi._WP(ctypes.sizeof(winapi._WP))
        n = wp.rcNorm
        return bool(winapi._u32.GetWindowPlacement(h, ctypes.byref(wp))) and not winapi._on_screen((n.left, n.top, n.right, n.bottom))
    r = ctypes.wintypes.RECT()
    return bool(winapi._u32.GetWindowRect(h, ctypes.byref(r))) and (winapi._is_parked_rect(r, h) or _is_stray(h))


def recover_ghosts():
    """Put back the windows that a dead winhands left parked off-screen at (-16000, 0), minimized where they were.
    A window the user already moved back on screen is left alone. Returns how many were restored."""
    n = 0
    free_children()
    for f in winapi._GHOST_DIR.glob("ghosts-*.json"):
        try:
            pid = int(f.stem.split("-", 1)[1])
        except ValueError:
            continue
        if pid == os.getpid() or winapi._alive_pid(pid):
            continue
        try:
            rows = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = {}
        for hs, v in rows.items():
            h = int(hs)
            if not winapi._u32.IsWindow(h) or not _left_away(h):
                continue
            if locking.WindowLocks().other_active(h):
                continue  # another live winhands session took over this window: do not minimize under it
            P = ctypes.wintypes.POINT
            iconic = bool(winapi._u32.IsIconic(h))  # the user minimized it since: it stays so
            opened = not iconic and getattr(winapi._u32, "GetForegroundWindow", lambda: 0)() == h and _is_stray(h)
            was_vis = v[1] in (1, 3) and not iconic and not opened
            wp = winapi._WP(ctypes.sizeof(winapi._WP), v[0] | (2 if v[1] == 3 else 0), 4 if was_vis else 7, P(v[2], v[3]), P(v[4], v[5]),
                     ctypes.wintypes.RECT(*v[6:10]))
            _sane_placement(wp)
            if opened:  # the user has it in front, as a sliver: now they see it
                wp.showCmd = 3 if wp.flags & 2 else 9  # SW_SHOWMAXIMIZED else SW_RESTORE
            style = getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(h, -16)
            if style & 0x40000000:  # marked as a child window by a session that died meanwhile (inputs._as_child)
                winapi._u32.SetWindowLongW(h, -16, style & ~0x40000000)
            for dlg in _owned_offscreen(h):  # its dialogs were parked too: on screen again when it is restored
                winapi._u32.SetWindowPos(dlg, 0, wp.rcNorm.left + 60, wp.rcNorm.top + 60, 0, 0, 0x0015)  # NOSIZE|NOZORDER|NOACTIVATE
            for dlg in winapi._owned(h):
                winapi._restore_alpha(dlg)
            if not was_vis and not opened:
                winapi._u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE: back to the taskbar, never steals focus
            winapi._u32.SetWindowPlacement(h, ctypes.byref(wp))
            if was_vis:
                fg = getattr(winapi._u32, "GetForegroundWindow", lambda: 0)()
                after = fg if (fg and fg != h) else 1
                if (wp.flags & 2) or v[1] == 3:
                    style = getattr(winapi._u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                    getattr(winapi._u32, "SetWindowLongW", lambda *a: 0)(h, -16, style | 0x01000000)
                    x0, y0, x1, y1 = winapi._zoomed_rect(wp.rcNorm)
                    winapi._slot_behind(h, after, x0, y0, x1 - x0, y1 - y0, 0x0010 | 0x0020)
                else:
                    winapi._slot_behind(h, after, 0, 0, 0, 0, 0x0013)
            try:
                winapi._dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)   # animations back on
                winapi._dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)  # uncloak if cloaked
            except Exception:
                pass
            n += 1
        f.unlink(missing_ok=True)
    return n


def _in_front(h):
    fg = winapi._u32.GetForegroundWindow()
    return fg == h or winapi._root_owner(fg) == h


def _may_take_front():
    """Raise ForegroundBlocked unless winhands may take the foreground now (see inputs.real_input_block)."""
    why = inputs.real_input_block(steal=True)  # never take the screen from the user's game / work unasked
    if why:
        raise inputs.ForegroundBlocked(why + inputs.BLOCK_HINT)


def _user_window(h):
    """A window the user has in front and would miss: not nothing, not the desktop or the taskbar, and not one that a
    session parked off-screen or minimized (each gave the front back to a different hidden window, and they fought)."""
    return (bool(h) and winapi._u32.IsWindowVisible(h) and winapi._class_name(h) not in winapi.SHELL_CLASSES and not _parked_far(h)
            and not getattr(winapi._u32, "IsIconic", lambda _: 0)(h))

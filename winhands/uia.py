"""UI Automation: Codex-style window trees (pure formatting logic + live desktop helpers).

One BuildUpdatedCache call fetches the whole window subtree (TreeScope=Subtree, filtered to
the control view and on-screen elements); pure functions prune, collapse and render it.
Element ids are bound to the latest snapshot of their window: acting on an id re-reads the
live element and fails closed (StaleTarget) if it vanished or changed.
"""
import collections, ctypes, ctypes.wintypes, json, logging, os, pathlib, re, subprocess, sys, threading, time

from . import inputs

logging.getLogger("comtypes").setLevel(logging.WARNING)

MAX_NAME = 60
INTERACTIVE = {"button", "check box", "combo box", "edit", "hyperlink", "list item", "menu item",
               "radio button", "slider", "spinner", "tab item", "tree item", "data item",
               "split button", "document", "header item"}
DROP = {"scroll bar", "thumb", "separator", "tool tip"}
CANVAS_ROLES = {"pane", "custom", "image", "document", "group"}
CONTAINERS = {"pane", "tool bar", "tab", "group", "custom", "menu bar", "status bar", "title bar",
              "list", "tree", "table", "header", "window"}
SHELL_HOSTS = {"shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe"}  # toasts, flyouts
RISKY = re.compile(r"\b(enviar|send|comprar|buy|pagar|pay|purchase|checkout|eliminar|delete|remove|"
                   r"instalar|install|permitir|allow|transferir|transfer|place order|suscribir|subscribe)\b", re.I)


# Enter in these sends a message: type(enter=True) / key('enter') need run(..., confirm=True).
# Matched against the exe name and the window title (WhatsApp Web lives in a browser title).
CHAT_APPS = re.compile(r"discord|whatsapp|telegram|slack|teams|signal|messenger", re.I)


class StaleTarget(Exception):
    """The element changed or disappeared since the snapshot: observe again."""


class GuardBlocked(Exception):
    """Risky action needs run(..., confirm=True) after asking the user."""


# ---------- pure logic (unit tested) ----------

def role_name(control_type_name):
    """'MenuItemControl' -> 'menu item'."""
    return re.sub(r"(?<!^)(?=[A-Z])", " ", control_type_name.replace("Control", "")).lower()


def risky(name):
    return bool(name) and bool(RISKY.search(name))


def is_chat(exe, title):
    return bool(CHAT_APPS.search(f"{exe} {title}"))


def route_line(target, fg):
    """Receipt of where real input went: the target window vs the actual foreground window."""
    f = lambda i: f'"{_clip(i["title"])}" hwnd={i["hwnd"]} exe={i["exe"]}' if i else "none"
    same = target and fg and target["hwnd"] == fg["hwnd"]
    warn = "" if same else "  <- MISMATCH: keys go to the foreground window, not the target"
    return f"input: target {f(target)} | foreground {f(fg)}{warn}"


def cap_lines(text, n=60):
    """Keep dumps short: first n lines + a count of the rest."""
    lines = text.splitlines()
    if len(lines) <= n:
        return text
    return "\n".join(lines[:n] + [f"... +{len(lines) - n} lines (observe() for all)"])


def _clip(s, n=MAX_NAME):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n] + "…"


def _is_text_leaf(n):
    return n["role"] == "text" and not n["children"]


def _prune_list(children, win_area):
    out = []
    for c in children:
        for k in prune(c, win_area):
            if out and _is_text_leaf(k) and _is_text_leaf(out[-1]) and len(out[-1]["name"]) < 180:
                out[-1]["name"] += " · " + k["name"]      # merge adjacent text-only siblings
            else:
                out.append(k)
    return out


def prune(node, win_area):
    """-> list of nodes replacing `node` (0 = dropped, children = flattened)."""
    if node["role"] in DROP:
        return []
    node = {**node, "children": _prune_list(node["children"], win_area)}
    if node["role"] in CONTAINERS:
        node["value"], node["settable"] = "", False  # legacy MSAA values on containers are noise
        if len(node["children"]) == 1 and node["role"] not in ("window", "list", "tree", "table"):
            return node["children"]                        # merge single-item groups
    has_kids = bool(node["children"])
    if not node["enabled"] and not node["name"] and not node["value"] and not has_kids:
        return []                                              # empty disabled
    x0, y0, x1, y1 = node["rect"]
    if node["role"] in CANVAS_ROLES and not has_kids and (x1 - x0) * (y1 - y0) >= 0.2 * win_area:
        return [{**node, "canvas": True}]                      # big childless surface: canvas
    descriptive = node["name"] or node["value"] or node["role"] in INTERACTIVE or node["focused"]
    if descriptive:
        return [node]
    return node["children"]                                    # unnamed container: flatten (or drop)


def collapse_lists(node, max_items=25):
    """Fold list/grid item cells into the item line; cap long lists with a summary."""
    kids = [collapse_lists(c, max_items) for c in node["children"]]
    items = [c for c in kids if c["role"] in ("list item", "data item")]
    for it in items:
        extra = []
        for d in flatten(it)[1:]:
            t = d["value"] or d["name"]
            if t and t != it["name"] and t not in extra:
                extra.append(t)
        it["extra"], it["children"] = extra, []
    capped = items or [c for c in kids if c["role"] == "tree item"]
    node = {**node, "children": kids}
    if len(capped) > max_items:
        drop = {id(c) for c in capped[max_items:]}
        node["children"] = [c for c in kids if id(c) not in drop]
        node["more"] = (max_items, len(capped))
    return node


def flatten(node):
    out = [node]
    for c in node["children"]:
        out += flatten(c)
    return out


def node_line(i, n):
    s = f"{i} {n['role']}"
    if n["name"]:
        s += f' "{_clip(n["name"], 200 if n["role"] == "text" else MAX_NAME)}"'  # merged texts carry data
    if n["value"] and n["value"] != n["name"]:
        s += f' Value: "{_clip(n["value"])}"'
    if n.get("extra"):
        s += " · " + " · ".join(_clip(e, 30) for e in n["extra"][:4])
    st = []
    if n["focused"]:
        st.append("focused")
    if not n["enabled"]:
        st.append("disabled")
    if n.get("selected"):
        st.append("selected")
    if n.get("checked"):
        st.append({"on": "checked", "off": "unchecked", "mixed": "mixed"}[n["checked"]])
    if n.get("expanded") is not None:
        st.append("expanded" if n["expanded"] else "collapsed")
    if n.get("settable"):
        st.append("settable")
    if n.get("scrollable"):
        st.append("scrollable")
    if n.get("canvas"):
        st.append("canvas")
    return s + (f" ({', '.join(st)})" if st else "")


class Registry:
    """Small ids that stay stable across snapshots; tracks the ids of each window's latest snapshot.
    Identity = (RuntimeId, role, name): MSAA-proxied UIs (Win32 ribbons) reuse RuntimeIds for other
    elements after re-layout, and some elements get a fresh RuntimeId each snapshot (paired back
    to their old id by role+name)."""
    def __init__(self):
        self.ids, self.key_of, self.rec, self.current, self.snap = {}, {}, {}, {}, {}
        self._next = 1

    @staticmethod
    def _key(n):
        return n["rid"], n["role"], n["name"]

    def id_of(self, n):
        return self.ids[self._key(n)]

    def assign(self, hwnd, flat):
        prev = self.snap.get(hwnd, {})
        keys = {self._key(n) for n in flat}
        gone = {}
        for i, sig in prev.items():
            if self.key_of.get(i) not in keys:
                gone.setdefault(sig, []).append(i)
        cur, snap = set(), {}
        for n in flat:
            k, sig = self._key(n), (n["role"], n["name"])
            i = self.ids.get(k)
            if i is None or i in cur:          # never two nodes with one id in a snapshot
                i = gone[sig].pop(0) if gone.get(sig) else self._new()
                self.ids[k] = i
            self.key_of[i], self.rec[i] = k, {**n, "hwnd": hwnd}
            cur.add(i)
            snap[i] = sig
        self.current[hwnd], self.snap[hwnd] = cur, snap

    def _new(self):
        self._next += 1
        return self._next - 1

    def lines(self, flat):
        return {self.id_of(n): node_line(self.id_of(n), n) for n in flat}


def render(node, reg, depth=0):
    lines = ["  " * depth + node_line(reg.id_of(node), node)]
    for c in node["children"]:
        lines.append(render(c, reg, depth + 1))
    if node.get("more"):
        shown, total = node["more"]
        lines.append("  " * (depth + 1) + f"(showing 1-{shown} of {total}; use find())")
    return "\n".join(lines)


def diff(before, after, cap=80):
    out = [f"- {line}" for i, line in before.items() if i not in after]
    for i, line in after.items():
        if i not in before:
            out.append(f"+ {line}")
        elif before[i] != line:
            out.append(f"~ {line}")
    if len(out) > cap:
        out = out[:cap] + [f"... +{len(out) - cap} more changes"]
    return "\n".join(out) or "(no change)"


def canvas_like(flat, win_rect):
    """True when the tree can't describe the UI: few useful nodes or a big canvas surface."""
    useful = [n for n in flat[1:] if n["role"] in INTERACTIVE or (n["role"] == "text" and n["name"])]
    if len(useful) < 5:
        return True
    if len(useful) >= 18:
        return False
    x0, y0, x1, y1 = win_rect
    area = max(1, (x1 - x0) * (y1 - y0))
    return any(n.get("canvas") and (n["rect"][2] - n["rect"][0]) * (n["rect"][3] - n["rect"][1]) >= 0.4 * area
               for n in flat)


def stale_reason(rec, live, need_rect=False):
    if live is None:
        return "element gone"
    if live["role"] != rec["role"]:
        return f"role changed ({rec['role']} -> {live['role']})"
    if live["name"] != rec["name"]:
        return f"name changed ({rec['name']!r} -> {live['name']!r})"
    if need_rect and any(abs(a - b) > 4 for a, b in zip(rec["rect"], live["rect"])):
        return "moved"
    return None


# ---------- live desktop ----------

P_RID, P_RECT, P_PID, P_TYPE, P_NAME, P_FOCUS, P_ENABLED, P_CLASS = 30000, 30001, 30002, 30003, 30005, 30008, 30010, 30012
P_INVOKE, P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TOGGLE_OK, P_VALUE_OK, P_LEGACY_OK = 30031, 30028, 30034, 30036, 30041, 30043, 30090
P_VALUE, P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE = 30045, 30046, 30070, 30079, 30086
_u32 = ctypes.windll.user32
_dwm = ctypes.windll.dwmapi
_EXE_CACHE = {}


def _top_hwnds():
    """Visible top-level hwnds (Win32 EnumWindows, front to back)."""
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(h, _):
        if _u32.IsWindowVisible(h):
            out.append(h)
        return True
    _u32.EnumWindows(cb, None)
    return out


def _title(h):
    buf = ctypes.create_unicode_buffer(512)
    _u32.GetWindowTextW(h, buf, 512)
    return buf.value


def _class_name(h):
    buf = ctypes.create_unicode_buffer(64)
    _u32.GetClassNameW(h, buf, 64)
    return buf.value


def _pid(h):
    pid = ctypes.c_ulong()
    _u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


def _enum_titles(t):
    """Visible top-level hwnds whose title contains t."""
    return [h for h in _top_hwnds() if t in _title(h).lower()]


def _modal(h):
    """Owned dialog: file picker, message box, or any window that blocks its owner. UIA nests these
    under their owner instead of listing them at the root, so they are found through Win32."""
    owner = _u32.GetWindow(h, 4)  # GW_OWNER
    if not owner:
        return False
    return _class_name(h) == "#32770" or not _u32.IsWindowEnabled(owner)


def _dialog_of(h):
    """Frontmost dialog owned by h, if any."""
    return next((x for x in _top_hwnds() if x != h and _u32.GetWindow(x, 4) == h and _modal(x)), None)


def _exe(pid):
    if not pid:
        return "?"
    cached = _EXE_CACHE.get(pid)
    if cached:
        return cached
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return "?"
    try:
        buf, n = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
        ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        name = os.path.basename(buf.value) if ok else "?"
        if name != "?":
            _EXE_CACHE[pid] = name
        return name
    finally:
        k.CloseHandle(h)


class _WP(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                ("ptMin", ctypes.wintypes.POINT), ("ptMax", ctypes.wintypes.POINT), ("rcNorm", ctypes.wintypes.RECT)]


# classic Win32 menus (menu()): a private user32 so these argtypes never clash with windll.user32 users
_mu = ctypes.WinDLL("user32", use_last_error=True)
_W = ctypes.wintypes
for _f, _a, _r in ((_mu.GetMenu, (_W.HWND,), _W.HMENU), (_mu.GetSubMenu, (_W.HMENU, ctypes.c_int), _W.HMENU),
                   (_mu.GetMenuItemCount, (_W.HMENU,), ctypes.c_int),
                   (_mu.GetMenuItemID, (_W.HMENU, ctypes.c_int), _W.UINT),
                   (_mu.GetMenuStringW, (_W.HMENU, _W.UINT, _W.LPWSTR, ctypes.c_int, _W.UINT), ctypes.c_int),
                   (_mu.PostMessageW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), _W.BOOL)):
    _f.argtypes, _f.restype = _a, _r


def _menu_text(t):
    """Menu item text as people say it: no '&' mnemonic, no shortcut after the tab, no trailing '...', any case."""
    return t.split("\t")[0].replace("&", "").strip().rstrip(".…").lower()


# ---------- dialogs of parked windows: keep them off the user's screen ----------

_WINEVENTPROC = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_long,
                                   ctypes.c_long, ctypes.c_uint, ctypes.c_uint)
_mu.SetWinEventHook.argtypes = (_W.UINT, _W.UINT, _W.HMODULE, _WINEVENTPROC, _W.DWORD, _W.DWORD, _W.UINT)
_mu.SetWinEventHook.restype = ctypes.c_void_p
_mu.UnhookWinEvent.argtypes, _mu.UnhookWinEvent.restype = (ctypes.c_void_p,), _W.BOOL
_mu.PostThreadMessageW.argtypes = (_W.DWORD, _W.UINT, _W.WPARAM, _W.LPARAM)
_mu.CreateWindowExW.argtypes = (_W.DWORD, _W.LPCWSTR, _W.LPCWSTR, _W.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, _W.HWND, _W.HMENU, _W.HINSTANCE, _W.LPVOID)
_mu.CreateWindowExW.restype = _W.HWND
_mu.RegisterShellHookWindow.argtypes = _mu.DeregisterShellHookWindow.argtypes = _mu.DestroyWindow.argtypes = (_W.HWND,)
_mu.RegisterWindowMessageW.argtypes, _mu.RegisterWindowMessageW.restype = (_W.LPCWSTR,), _W.UINT


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [("cbSize", _W.UINT), ("hwnd", _W.HWND), ("dwFlags", _W.DWORD), ("uCount", _W.UINT),
                ("dwTimeout", _W.DWORD)]


_mu.FlashWindowEx.argtypes = (ctypes.POINTER(_FLASHWINFO),)


class DialogParker:
    """Windows puts every new dialog on a visible monitor, so a dialog opened by a parked window (Guardar como,
    a message box) pops up on the user's screen. While there are parked windows, an out-of-context WinEvent hook
    (EVENT_OBJECT_SHOW: no input hook, no DLL) hands each shown top-level window to on_show, which moves the
    dialogs of parked owners off-screen next to them."""

    def __init__(self, on_show, on_create=None):
        self.on_show, self.on_create, self.thread, self.tid = on_show, on_create, None, None
        self.ready = threading.Event()
        self._proc = _WINEVENTPROC(self._event)  # kept alive: the hook calls it from its own thread
        self._si = None

    def _event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if hwnd and id_object == 0 and id_child == 0:  # OBJID_WINDOW: the window itself
            fn = self.on_show if event == 0x8002 else self.on_create if event == 0x8000 else None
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
        _fast_gil(True)
        self._si = True
        self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-dialogs")
        self.thread.start()
        self.ready.wait(1)

    def stop(self):
        if self.running() and self.tid:
            _mu.PostThreadMessageW(self.tid, 0x0012, 0, 0)  # WM_QUIT
            self.thread.join(1)
        self.thread = self.tid = None
        if self._si:
            _fast_gil(False)
            self._si = None

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create the queue before tid is published
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        hook = _mu.SetWinEventHook(0x8000, 0x8002, None, self._proc, 0, 0, 0x0002)  # CREATE..SHOW; OUTOFCONTEXT|SKIPOWN
        self.ready.set()
        try:
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if hook:
                _mu.UnhookWinEvent(hook)


def _owned(owner):
    """Top-level windows owned (directly or not) by `owner`."""
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(h, _):
        if h != owner and _u32.GetAncestor(h, 3) == owner:
            out.append(h)
        return True
    _u32.EnumWindows(cb, None)
    return out


def _fade(h):
    """Make a window of another app fully transparent (WS_EX_LAYERED, alpha 0); False if it is layered already."""
    ex = _u32.GetWindowLongW(h, -20)  # GWL_EXSTYLE
    if ex & 0x80000:
        return False
    _u32.SetWindowLongW(h, -20, ex | 0x80000)
    _u32.SetLayeredWindowAttributes(h, 0, 0, 2)  # LWA_ALPHA, 0
    return True


def _unfade_window(h):
    if _u32.IsWindow(h):
        _u32.SetWindowLongW(h, -20, _u32.GetWindowLongW(h, -20) & ~0x80000)
        _u32.RedrawWindow(h, None, None, 0x0485)  # INVALIDATE|ERASE|FRAME|ALLCHILDREN


def _restore_alpha(h):
    """A window left fully transparent (by a winhands that died between creating and parking it) shows again."""
    alpha, flags = ctypes.c_ubyte(), ctypes.wintypes.DWORD()
    if _u32.GetWindowLongW(h, -20) & 0x80000 and _u32.GetLayeredWindowAttributes(
            h, None, ctypes.byref(alpha), ctypes.byref(flags)) and flags.value & 2 and alpha.value == 0:
        _unfade_window(h)


def _owned_offscreen(owner):
    """Top-level windows owned by `owner` that sit parked off-screen."""
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(h, _):
        r = ctypes.wintypes.RECT()
        if h != owner and _u32.GetAncestor(h, 3) == owner and _u32.GetWindowRect(h, ctypes.byref(r)) and r.left <= -15000:
            out.append(h)
        return True
    _u32.EnumWindows(cb, None)
    return out


# ---------- ghost journal: windows a killed winhands left off-screen get their place back ----------

_GHOST_DIR = pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home()) / "winhands"


def _ghost_file(pid=None):
    return _GHOST_DIR / f"ghosts-{pid or os.getpid()}.json"


def _alive_pid(pid):
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def _wp_row(wp):
    return [wp.flags, wp.showCmd, wp.ptMin.x, wp.ptMin.y, wp.ptMax.x, wp.ptMax.y,
            wp.rcNorm.left, wp.rcNorm.top, wp.rcNorm.right, wp.rcNorm.bottom]


class GhostBook(dict):
    """hwnd -> original WINDOWPLACEMENT of the windows parked off-screen, mirrored to a file per process: if this
    server dies mid-run (session closed, crash), the next winhands puts those windows back (recover_ghosts)."""

    def _save(self):
        try:
            if self:
                _GHOST_DIR.mkdir(parents=True, exist_ok=True)
                _ghost_file().write_text(json.dumps({str(h): _wp_row(wp) for h, wp in self.items()
                                                     if isinstance(wp, _WP)}), encoding="utf-8")
            else:
                _ghost_file().unlink(missing_ok=True)
        except OSError:
            pass  # the journal is a safety net: never break an action over it

    def __setitem__(self, h, wp):
        super().__setitem__(h, wp)
        self._save()

    def __delitem__(self, h):
        super().__delitem__(h)
        self._save()

    def pop(self, h, *default):
        had = h in self
        out = super().pop(h, *default)
        if had:
            self._save()
        return out


def recover_ghosts():
    """Put back the windows that a dead winhands left parked off-screen at (-16000, 0), minimized where they were.
    A window the user already moved back on screen is left alone. Returns how many were restored."""
    n = 0
    for f in _GHOST_DIR.glob("ghosts-*.json"):
        try:
            pid = int(f.stem.split("-", 1)[1])
        except ValueError:
            continue
        if pid == os.getpid() or _alive_pid(pid):
            continue
        try:
            rows = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = {}
        for hs, v in rows.items():
            h = int(hs)
            r = ctypes.wintypes.RECT()
            if not _u32.IsWindow(h) or not _u32.GetWindowRect(h, ctypes.byref(r)) or r.left > -15000:
                continue
            P = ctypes.wintypes.POINT
            wp = _WP(ctypes.sizeof(_WP), v[0], 7, P(v[2], v[3]), P(v[4], v[5]), ctypes.wintypes.RECT(*v[6:10]))
            for dlg in _owned_offscreen(h):  # its dialogs were parked too: on screen again when it is restored
                _u32.SetWindowPos(dlg, 0, v[6] + 60, v[7] + 60, 0, 0, 0x0015)  # NOSIZE|NOZORDER|NOACTIVATE
            for dlg in _owned(h):
                _restore_alpha(dlg)
            _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE: back to the taskbar, never steals focus
            _u32.SetWindowPlacement(h, ctypes.byref(wp))
            try:
                _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)  # uncloak
                _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)   # animations back on
            except Exception:
                pass
            n += 1
        f.unlink(missing_ok=True)
    return n


BROWSERS = {"brave.exe", "chrome.exe", "msedge.exe", "opera.exe", "vivaldi.exe", "chromium.exe", "thorium.exe"}
_BTN = {"new_tab": ("nueva pestaña", "new tab"), "reload": ("volver a cargar", "reload"),
        "back": ("volver", "back"), "forward": ("adelante", "forward"), "close": ("cerrar", "close")}


def browser_action(spec):
    """What a Chromium browser shortcut does, as ("button", key of _BTN) / ("tab", "next"|"prev"|index|"last") /
    ("close_tab", None), or None for keys the page should get (ctrl+a/c/v, an app's own ctrl+s...)."""
    k = "+".join(p.strip().lower().replace("control", "ctrl") for p in spec.split("+"))
    if k in ("ctrl+t",):
        return "button", "new_tab"
    if k in ("ctrl+r", "f5"):
        return "button", "reload"
    if k == "alt+left":
        return "button", "back"
    if k == "alt+right":
        return "button", "forward"
    if k in ("ctrl+w", "ctrl+f4"):
        return "close_tab", None
    if k in ("ctrl+tab", "ctrl+pgdn"):
        return "tab", "next"
    if k in ("ctrl+shift+tab", "ctrl+pgup"):
        return "tab", "prev"
    if k == "ctrl+9":
        return "tab", "last"
    if len(k) == 6 and k.startswith("ctrl+") and k[5] in "12345678":
        return "tab", int(k[5]) - 1
    return None


SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
SWITCHERS = SHELL_CLASSES | {"XamlExplorerHostIslandWindow", "MultitaskingViewFrame", "TaskListThumbnailWnd",
                             "TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow"}


DEBUG_FOCUS = False  # trace every foreground event the guard sees
_gil_users = [0, None]


def _fast_gil(on):
    """While winhands watches windows, its hook threads get the GIL within 1 ms (default 5 ms)."""
    if on:
        if not _gil_users[0]:
            _gil_users[1] = sys.getswitchinterval()
            sys.setswitchinterval(0.001)
        _gil_users[0] += 1
    elif _gil_users[0]:
        _gil_users[0] -= 1
        if not _gil_users[0] and _gil_users[1]:
            sys.setswitchinterval(_gil_users[1])


def _pid_of(h):
    pid = ctypes.wintypes.DWORD()
    _u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


class FocusGuard:
    """Safety net for "never take the user's screen". While winhands acts, a window of an app it drives that comes
    to the front without the user clicking it (an app activating itself, a UIA call, a dialog) hands the foreground
    straight back to the window the user had in front. The user switching windows is followed, never fought.
    Out-of-context WinEvent hook (EVENT_SYSTEM_FOREGROUND): no input hook, no DLL."""

    def __init__(self, desk):
        self.desk, self.user, self.until, self.gave, self.hwnds = desk, 0, 0.0, [], set()
        self.trace = collections.deque(maxlen=60)  # (time, hwnd, decision): what the guard saw and did
        self.thread = self.tid = None
        self.ready = threading.Event()
        self._proc = _WINEVENTPROC(self._event)
        self.hk_vk, self._busy, self.block_f22 = 0, False, True
        self.prev, self.on_summon = 0, None  # on_summon(hwnd): the user picked a parked window (server unparks it)

    def arm(self, fg=None):
        """A run or observe starts: refresh what winhands drives and which window is the user's. A driven window
        found in front is never taken for the user's: it grabbed the screen after the last step, so the user's
        window gets it back now. While armed the guard also polls the foreground every 15 ms: restoring a
        Chromium window can activate it without any foreground WinEvent."""
        if time.monotonic() > self.until:
            self.hwnds = set()  # a new task: forget the windows of the last one
        self.hwnds |= self._driven()
        fg = _u32.GetForegroundWindow() if fg is None else fg
        root = (_u32.GetAncestor(fg, 3) or fg) if fg else 0
        self.until = float("inf")
        if root and root in self.hwnds:
            if self.user and _u32.IsWindow(self.user):
                self._give_back(fg)
        else:
            self.user = fg if _user_window(fg) else 0
        _fast_gil(True)
        if self.user and not (self.thread and self.thread.is_alive()):
            self.ready.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-focus")
            self.thread.start()
            self.ready.wait(1)
        elif self.tid:
            _mu.PostThreadMessageW(self.tid, 0x0400, 0, 0)  # WM_USER: wake the loop so it starts polling

    def disarm(self, grace=30.0):
        """A run ended: keep watching while the agent thinks between steps (Chromium activates itself seconds
        after the input that woke it). done() ends the task: then only a short tail."""
        self.hwnds |= self._driven()
        self.until = time.monotonic() + grace
        _fast_gil(False)

    def _event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if DEBUG_FOCUS:
            self.trace.append((round(time.monotonic(), 3), hwnd, f"event busy={self._busy} user={self.user} "
                               f"until={round(self.until - time.monotonic(), 1)} driven={sorted(self.hwnds)}"))
        if self._busy:  # reclaiming pumps messages: a nested foreground event is the one we caused
            return
        self._busy = True
        try:
            self.check(hwnd)
        except Exception:
            pass
        finally:
            self._busy = False

    def _reclaim(self, u):
        """Chromium beats Windows' focus lock by sending itself a hotkey (the process that got the last input may
        set the foreground). The guard does the same to hand the screen back: it sends itself F24 (registered as
        its own hotkey: no app or game ever receives it), waits for the WM_HOTKEY, then sets the foreground."""
        if not self.hk_vk:
            return False
        ev = [inputs.INPUT(1, inputs._U(ki=inputs.KEYBDINPUT(self.hk_vk, 0, up, 0, 0))) for up in (0, 2)]
        inputs.last_tick[0] = inputs._k32.GetTickCount()  # user_idle() must not take this for the user
        inputs._raw(*ev)
        msg, end, got = ctypes.wintypes.MSG(), time.monotonic() + 0.1, False
        if not (self.thread and threading.get_ident() == self.thread.ident):
            time.sleep(0.03)  # the WM_HOTKEY lands on the guard's thread: our process got the input all the same
            end = 0
        while time.monotonic() < end:
            if _u32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):  # WM_HOTKEY, PM_REMOVE
                got = True
                break
            time.sleep(0.002)
        inputs.last_tick[0] = inputs._k32.GetTickCount()
        _u32.SetForegroundWindow(u)
        return _u32.GetForegroundWindow() == u

    def _driven(self):
        """Top-level windows winhands drives. Called from the run's thread only: the hook thread must not touch
        UI Automation (COM objects of another thread fail there, and the guard then mistook the app for the user)."""
        d = self.desk() if callable(self.desk) else self.desk
        hs = list(getattr(d, "ghosts", {}) or {}) + list(getattr(d, "detached", {}) or {})
        w = getattr(d, "win", None)
        try:  # the target counts while it is out of the user's sight (minimized / parked): a window the user
            if w is not None:  # can see stays theirs to click
                h = w.NativeWindowHandle
                if h in hs or _u32.IsIconic(h):
                    hs.append(h)
        except Exception:
            pass
        return {h for h in hs if h}

    @staticmethod
    def _picked(prev):
        """The window came up from the taskbar or the task switcher: the one in front just before was one of
        them, or the mouse is on one."""
        if prev and _class_name(_u32.GetAncestor(prev, 2) or prev) in SWITCHERS:
            return True
        pt = _W.POINT()
        if not _u32.GetCursorPos(ctypes.byref(pt)):
            return False
        under = _u32.WindowFromPoint(pt)
        return bool(under) and _class_name(_u32.GetAncestor(under, 2) or under) in SWITCHERS

    def check(self, h):
        prev, self.prev = self.prev, h
        u = self.user
        if not u or not h or h == u or inputs.consent or time.monotonic() > self.until:
            return
        root = _u32.GetAncestor(h, 3) or h  # GA_ROOTOWNER: a dialog of the user's own window is theirs
        if root == u:
            return
        if not _u32.IsWindow(u):
            self.user = 0
            return
        idle = inputs.user_idle() >= 0.6
        # A window winhands drives is never the user's while it works (it sits off-screen or minimized): Chromium
        # activates itself now and then on background input, even under Windows' focus lock. Another window of
        # a driven app (its popup, a new browser window) counts too while the user is not touching anything.
        mine = root in self.hwnds or (idle and _pid_of(root) in {_pid_of(x) for x in self.hwnds})
        if mine and root in self.hwnds and not idle and self._picked(prev):
            # the user clicked a parked window's taskbar button or chose it in Alt+Tab: it is theirs now. It goes
            # back on screen where it was (it sat off-screen between steps) and the guard follows them.
            self.hwnds.discard(root)
            self.user = root
            self.trace.append((round(time.monotonic(), 3), h, "user picked a parked window"))
            if self.on_summon:
                self.on_summon(root)
            return
        if not mine and (not idle or self.until != float("inf")):
            # the user switched windows, or between steps an app of theirs came up by itself (a game that
            # finished loading): follow, never fight
            if _user_window(h):
                self.user = h
            self.trace.append((round(time.monotonic(), 3), h, "user"))
            return
        # an app winhands drives jumped up, or something came up during a step with nobody at the keyboard
        self._give_back(h)

    def _give_back(self, h):
        u = self.user
        now = time.monotonic()
        self.gave = [t for t in self.gave if now - t < 2] + [now]
        if len(self.gave) > 6:
            self.trace.append((round(now, 3), h, "too many"))
            return  # something keeps grabbing it: do not fight forever
        # plain SetForegroundWindow first; Windows' lock refuses it, so earn the right the way Chromium does (F24
        # hotkey, ~1 ms); attaching to the app's thread is the last resort: it waits while that thread is busy
        ok = bool(_u32.SetForegroundWindow(u)) and _u32.GetForegroundWindow() == u
        for i in range(3):
            if ok:
                break
            ok = self._reclaim(u) or (i == 2 and _give_foreground(u))
        ms = round((time.monotonic() - now) * 1000)
        self.trace.append((round(now, 3), h, f"given back in {ms} ms" if ok else f"give back FAILED ({ms} ms)"))

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        hook = _mu.SetWinEventHook(0x0003, 0x0003, None, self._proc, 0, 0, 0x0000)  # FOREGROUND; OUTOFCONTEXT: our own calls count too
        for vk in (0x87, 0x86):  # F24, F23: keys no keyboard has; another winhands may hold one
            if _u32.RegisterHotKey(None, 0x5A00 + vk, 0x4000, vk):  # MOD_NOREPEAT, thread hotkey
                self.hk_vk = vk
                break
        # a driven window whose bid for the front was refused flashes its taskbar button for seconds: a hidden,
        # never shown window hears the shell's HSHELL_FLASH and stops it at once
        shell_msg = _mu.RegisterWindowMessageW("SHELLHOOK")
        shell_win = _mu.CreateWindowExW(0x80, "Static", None, 0x80000000, 0, 0, 0, 0, None, None, None, None)
        if shell_win:
            _mu.RegisterShellHookWindow(shell_win)
        self.ready.set()
        last, blocking = 0, False
        try:
            while True:
                armed = bool(self.user) and time.monotonic() <= self.until
                if armed != blocking:
                    # Chromium (Chrome, Edge, Brave, Electron apps) brings itself to the front past Windows' focus
                    # lock with a hotkey it sends itself (ForegroundHelper: RegisterHotKey F22 + SendInput F22).
                    # Holding F22 while winhands works makes that trick fail: no self-activation over the user's
                    # window. Released when the guard rests, so links the user opens bring their browser up.
                    if armed:
                        blocking = self.block_f22 and bool(_u32.RegisterHotKey(None, 0x5B85, 0, 0x85))
                    else:
                        _u32.UnregisterHotKey(None, 0x5B85)
                        blocking = False
                _u32.MsgWaitForMultipleObjects(0, None, False, 15 if armed else 0xFFFFFFFF, 0x04FF)  # QS_ALLINPUT
                while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE (also runs WinEvents)
                    if msg.message == 0x0012:  # WM_QUIT
                        return
                    if msg.message == 0x0312 and msg.wParam == 0x5B85:  # WM_HOTKEY F22: an app tried to jump up
                        self.trace.append((round(time.monotonic(), 3), 0, "blocked a self-activation (F22)"))
                        continue
                    if shell_win and msg.message == shell_msg and msg.wParam == 0x8006:  # HSHELL_FLASH
                        self._unflash(msg.lParam)
                        continue
                    _u32.TranslateMessage(ctypes.byref(msg))
                    _u32.DispatchMessageW(ctypes.byref(msg))
                if armed and not self._busy:
                    fg = _u32.GetForegroundWindow()
                    if fg != last:
                        last = fg
                        self._busy = True
                        try:
                            self.check(fg)
                        except Exception:
                            pass
                        finally:
                            self._busy = False
        finally:
            if hook:
                _mu.UnhookWinEvent(hook)
            if self.hk_vk:
                _u32.UnregisterHotKey(None, 0x5A00 + self.hk_vk)
            if blocking:
                _u32.UnregisterHotKey(None, 0x5B85)
            if shell_win:
                _mu.DeregisterShellHookWindow(shell_win)
                _mu.DestroyWindow(shell_win)

    def _unflash(self, h):
        """Stop the taskbar flash of a window winhands drives (a refused self-activation), while the guard works."""
        if not h or time.monotonic() > self.until or (_u32.GetAncestor(h, 3) or h) not in self.hwnds:
            return
        fw = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), h, 0, 0, 0)  # FLASHW_STOP
        _mu.FlashWindowEx(ctypes.byref(fw))
        self.trace.append((round(time.monotonic(), 3), h, "stopped a taskbar flash"))


def _in_front(h):
    fg = _u32.GetForegroundWindow()
    return fg == h or _u32.GetAncestor(fg, 3) == h


def _may_take_front():
    """Raise ForegroundBlocked unless winhands may take the foreground now (see inputs.real_input_block)."""
    why = inputs.real_input_block(steal=True)  # never take the screen from the user's game / work unasked
    if why:
        raise inputs.ForegroundBlocked(why + inputs.BLOCK_HINT)


def _user_window(h):
    """A window the user has in front and would miss: not nothing, not the desktop or the taskbar."""
    return bool(h) and _u32.IsWindowVisible(h) and _class_name(h) not in SHELL_CLASSES


def _give_foreground(h):
    """Give the foreground back to the user's window h (they had it before something of ours took it)."""
    if _u32.SetForegroundWindow(h) and _u32.GetForegroundWindow() == h:
        return True
    fg_tid = _u32.GetWindowThreadProcessId(_u32.GetForegroundWindow(), None)
    me = inputs._k32.GetCurrentThreadId()
    if fg_tid and fg_tid != me and _u32.AttachThreadInput(me, fg_tid, True):
        try:  # sharing the current foreground thread's input state lets us hand the foreground on
            _u32.SetForegroundWindow(h)
        finally:
            _u32.AttachThreadInput(me, fg_tid, False)
    return _u32.GetForegroundWindow() == h


def window_entry(names, window_title):
    """Index of the browser window titled window_title in Chromium's "Move tab to another window" submenu, whose
    entries read "<active tab title> y 2 pestañas más" / "<title> and 2 more tabs" (long titles cut with '…'),
    plus "Nueva ventana" / "New window". The only other window when the title does not settle it; else None."""
    title = window_title.rsplit(" - ", 1)[0].strip()  # "Correo - Outlook - Brave" -> "Correo - Outlook"
    short = lambda t: re.sub(r"\s+(y|and)\s+\d+\s+(pestañas?|more tabs?)(\s+más)?$", "", t).rstrip("…").strip()
    others = [i for i, n in enumerate(names) if n.strip().lower() not in ("nueva ventana", "new window")]
    hit = [i for i in others if title and short(names[i]) and (short(names[i]).startswith(title)
                                                                or title.startswith(short(names[i])))]
    if len(hit) == 1:
        return hit[0]
    return others[0] if len(others) == 1 else None


class Desk:
    def __init__(self, deny=()):
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient
        self.auto, self.deny = auto, [d.lower() for d in deny]
        self.reg = Registry()
        self.last = {}          # hwnd -> {id: line} at last observe (diff baseline)
        self.flat = {}          # hwnd -> nodes of the latest snapshot (find() cache)
        self.canvas = {}        # hwnd -> canvas-like at the latest observe (after_action skips its diff)
        self.ghosts = GhostBook()  # hwnd -> original _WP (WINDOWPLACEMENT) for minimized windows kept active off-screen
        self.win = None         # current target window (uiautomation Control)
        self.before = set()     # top-level windows before the current action
        self.hidden = set()     # our own overlay windows
        self.confirmed = False  # guardian: risky actions allowed for this run
        self.acted = False      # whether this run performed any UI action
        self.done_flag = False  # release ghosts after after_action() when done() was called
        self.detached = {}      # hwnd of a tab click() moved to its own window -> {"orig": browser hwnd, "tab": name}
        self.parked = {}        # dialog hwnd -> (parked owner, x, y on screen where Windows had put it)
        self._park_lock = threading.Lock()
        self.faded = set()       # windows made transparent at creation, until they are parked
        self.parker = DialogParker(self._park_dialog, self._fade_new)
        self.last_ghost_use = 0.0
        self.stop = lambda: None
        self.ct = dict(auto.ControlTypeNames)
        ia = _AutomationClient.instance().IUIAutomation
        cr, cr_g = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        for pid in (P_RID, P_RECT, P_PID, P_TYPE, P_NAME, P_FOCUS, P_ENABLED, P_CLASS, P_INVOKE,
                    P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TOGGLE_OK, P_VALUE_OK, P_LEGACY_OK, P_VALUE,
                    P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE):
            cr.AddProperty(pid)
            cr_g.AddProperty(pid)
        cr.TreeScope = cr_g.TreeScope = 7  # element + children + descendants, in one cross-process call
        cr.TreeFilter = ia.CreateAndCondition(ia.ControlViewCondition, ia.CreatePropertyCondition(30022, False))
        cr_g.TreeFilter = ia.ControlViewCondition
        self.cr, self.cr_ghost = cr, cr_g

    # --- ghost mode (minimized windows active off-screen in background) ---
    def ensure_ghost(self, h):
        """If hwnd is minimized (IsIconic), move it off-screen to (-16000, 0) via WINDOWPLACEMENT (cloaked
        during the transition, no DWM animation, HWND_BOTTOM, SW_SHOWNOACTIVATE) so UIA, PrintWindow and
        background input work on all window types (including WS_EX_NOREDIRECTIONBITMAP Chromium/Electron)
        while the user never sees it pop up or loses focus."""
        if not h or not _u32.IsWindow(h):
            return False
        self.last_ghost_use = time.monotonic()
        if h in self.ghosts and not _u32.IsIconic(h):
            return True
        if not _u32.IsIconic(h):
            return False
        if getattr(self, "parker", None):
            self.parker.start()  # before the owner shows: its dialogs show with it
        wp0 = self.ghosts.get(h)
        if not isinstance(wp0, _WP):
            wp0 = _WP(ctypes.sizeof(_WP))
            _u32.GetWindowPlacement(h, ctypes.byref(wp0))
            self.ghosts[h] = wp0
        w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
        h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top)
        try:
            _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)   # DWMWA_TRANSITIONS_FORCEDISABLED
            _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(1)), 4)  # DWMWA_CLOAK during move
        except Exception:
            pass
        wp = _WP(ctypes.sizeof(_WP), 0, 7, wp0.ptMin, wp0.ptMax, ctypes.wintypes.RECT(-16000, 0, -16000 + w, h_px))
        _u32.SetWindowPlacement(h, ctypes.byref(wp))                              # update rcNorm while SW_SHOWMINNOACTIVE
        _u32.ShowWindow(h, 4)                                                     # SW_SHOWNOACTIVATE to (-16000, 0)
        _u32.SetWindowPos(h, 1, -16000, 0, w, h_px, 0x0010)                      # HWND_BOTTOM | SWP_NOACTIVATE
        try:
            _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)  # uncloak off-screen for PrintWindow
        except Exception:
            pass
        time.sleep(0.03)
        return True

    def unghost(self, h, minimize=True):
        """Restore a ghost-minimized window to its exact original WINDOWPLACEMENT (re-minimized if minimize=True,
        or restored/maximized onto its original monitor if minimize=False)."""
        wp0 = self.ghosts.pop(h, None)
        self._unpark(h)
        if not self.ghosts and getattr(self, "parker", None):
            self.parker.stop()
        if wp0 is None or not _u32.IsWindow(h):
            return
        if not isinstance(wp0, _WP):
            return
        try:
            _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(1)), 4)
        except Exception:
            pass
        wp = _WP(ctypes.sizeof(_WP), wp0.flags, wp0.showCmd, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
        if minimize:
            _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE first
            wp.showCmd = 7         # SW_SHOWMINNOACTIVE: preserves WPF_RESTORETOMAXIMIZED in wp.flags and never steals focus
        else:
            wp.showCmd = 3 if (wp0.flags & 2) else 9  # SW_SHOWMAXIMIZED if WPF_RESTORETOMAXIMIZED else SW_RESTORE
        _u32.SetWindowPlacement(h, ctypes.byref(wp))
        try:
            _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)
            _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)
        except Exception:
            pass

    def _fade_new(self, h):
        """A window was just created: if a parked window owns it (a dialog on its way: Guardar como, a message box),
        make it fully transparent until it is parked off-screen, so the user never sees a frame of it."""
        owner = _u32.GetAncestor(h, 3)
        if not owner or owner == h or owner not in self.ghosts:
            return
        if _u32.GetAncestor(h, 1) != _u32.GetDesktopWindow():  # GA_PARENT: top-level windows only
            return
        if _class_name(h) != "#32770":
            return  # Win32 dialogs only: restyling an app's own popup (Chromium's autofill list) activates the app
        if _fade(h):
            with self._park_lock:
                self.faded.add(h)

    def _unfade(self, h):
        faded = getattr(self, "faded", None)
        if not faded or h not in faded:
            return
        with self._park_lock:
            faded.discard(h)
        _unfade_window(h)

    def _park_dialog(self, h):
        """A window just showed: if it is a dialog of a parked window, move it off-screen next to its owner.
        Either way a window faded at creation is made visible again (off-screen if parked)."""
        try:
            self._park(h)
        finally:
            self._unfade(h)

    def _park(self, h):
        owner = _u32.GetAncestor(h, 3)  # GA_ROOTOWNER: a confirm box owned by a file dialog counts too
        if not owner or owner == h or owner not in self.ghosts:
            return
        if _class_name(h) != "#32770" and _u32.IsWindowEnabled(owner):
            return  # menus, tooltips, tool windows stay: only Win32 dialogs and windows that block their owner
        r, o = ctypes.wintypes.RECT(), ctypes.wintypes.RECT()
        if not _u32.GetWindowRect(h, ctypes.byref(r)) or r.left <= -15000:
            return
        if not _u32.GetWindowRect(owner, ctypes.byref(o)):
            return
        with self._park_lock:
            self.parked.setdefault(h, (owner, r.left, r.top))
        _u32.SetWindowPos(h, 0, o.left + 60, o.top + 60, 0, 0, 0x0015)  # SWP_NOSIZE|NOZORDER|NOACTIVATE

    def _unpark(self, owner):
        """Put the dialogs of `owner` back where Windows had placed them (the owner leaves the parking)."""
        if not getattr(self, "parked", None):
            return
        with self._park_lock:
            mine = [(d, x, y) for d, (o, x, y) in self.parked.items() if o == owner or not _u32.IsWindow(d)]
            for d, _, _ in mine:
                self.parked.pop(d, None)
        for d, x, y in mine:
            if _u32.IsWindow(d):
                _u32.SetWindowPos(d, 0, x, y, 0, 0, 0x0015)

    def check_ghosts(self):
        """Prune closed windows from ghosts."""
        for h in list(self.ghosts):
            if not _u32.IsWindow(h):
                self.ghosts.pop(h, None)

    def release_idle(self, idle):
        """Parked windows stay parked between the steps of a task: re-minimizing and restoring a browser on every
        step made Chromium re-activate itself over the user's window. They go back once the agent has not used
        them for `idle` seconds (done() releases them at once)."""
        if self.ghosts and time.monotonic() - self.last_ghost_use > idle:
            self.release_ghosts()
            return True
        return False

    def release_ghosts(self):
        """Re-minimize all ghosted windows back to their original WINDOWPLACEMENT."""
        inputs.release_page_focus()
        for h in list(self.ghosts):
            self.unghost(h, minimize=True)

    def minimize(self, target=None):
        """Put a window into background Ghost Mode (minimized/invisible to the user, active for winhands)."""
        self.acted = True
        w = self.resolve(target)
        h = w.NativeWindowHandle
        if h not in self.ghosts:
            if not _u32.IsIconic(h):
                wp0 = _WP(ctypes.sizeof(_WP))
                _u32.GetWindowPlacement(h, ctypes.byref(wp0))
                if _u32.IsZoomed(h):
                    wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
                wp0.showCmd = 2     # SW_SHOWMINIMIZED
                self.ghosts[h] = wp0
                try:
                    _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)
                    _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
                _u32.ShowWindow(h, 6)  # SW_MINIMIZE: also hands foreground back to previous window
            self.ensure_ghost(h)
        self.win = w
        return f'{w.Name} (minimized/background)'

    # --- windows ---
    def _wins(self):
        out = {}
        for h in _top_hwnds():
            if h not in self.hidden and (_title(h) or _modal(h)):
                w = self.auto.ControlFromHandle(h)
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
            return w.Name is not None and _exe(w.ProcessId).lower() not in SHELL_HOSTS
        except Exception:
            return False

    @staticmethod
    def _alive(w):
        try:
            return w is not None and bool(_u32.IsWindow(w.NativeWindowHandle))
        except Exception:
            return False

    def _guard(self, w):
        if any(d in (w.Name or "").lower() for d in self.deny):
            raise PermissionError(f"window {w.Name!r} is on the denylist")

    def resolve(self, target=None):
        """hwnd int, title substring, or None (current target, else foreground window)."""
        self.check_ghosts()
        if isinstance(target, int):
            w = self.auto.ControlFromHandle(target)
            if not w:
                raise LookupError(f"no window with hwnd {target}")
        elif target:
            t = target.lower()
            ws = [self.auto.ControlFromHandle(h) for h in _enum_titles(t) if h not in self.hidden]
            ws = [w for w in ws if w]
            if not ws:
                ws = [w for w in self._wins().values() if t in (w.Name or "").lower()]
            if not ws:
                raise LookupError(f"no window matching {target!r}; see windows()")
            cur_h = self.win.NativeWindowHandle if self._alive(self.win) else 0
            fg = _u32.GetForegroundWindow()
            w = next((x for x in ws if x.NativeWindowHandle == cur_h),
                     next((x for x in ws if x.NativeWindowHandle == fg), ws[0]))
        elif self._alive(self.win):
            w = self.win
        else:
            fg_ctl = self.auto.GetForegroundControl()
            w = fg_ctl.GetTopLevelControl() if fg_ctl else None
            if not w:
                fg = _u32.GetForegroundWindow()
                w = self.auto.ControlFromHandle(fg) if fg else next(iter(self._wins().values()), None)
                if not w:
                    raise LookupError("no foreground window found; specify target")
        self._guard(w)
        self.ensure_ghost(w.NativeWindowHandle)  # first: a minimized owner hides its dialogs until it is parked again
        for _ in range(4):  # a modal dialog disables its owner: act on the dialog (pickers can nest a confirm box)
            if _u32.IsWindowEnabled(w.NativeWindowHandle):
                break
            dlg = _dialog_of(w.NativeWindowHandle)
            if not dlg:
                break
            if getattr(self, "parker", None) and self.parker.running():
                self._park_dialog(dlg)  # already showing when its owner was parked, or missed by the hook
            w = self.auto.ControlFromHandle(dlg)
        self._guard(w)
        self.ensure_ghost(w.NativeWindowHandle)
        return w

    @staticmethod
    def _info(w):
        return {"title": w.Name or "", "hwnd": w.NativeWindowHandle, "exe": _exe(w.ProcessId)}

    def target_info(self):
        return self._info(self.win) if self._alive(self.win) else None

    def foreground_info(self):
        """Top-level window that has the keyboard focus right now (where keys really land)."""
        fg = _u32.GetForegroundWindow()
        targeted = self._alive(self.win) and self.win.NativeWindowHandle == fg
        h = fg if targeted else _u32.GetAncestor(fg, 3)  # GA_ROOTOWNER: an untargeted dialog counts as its owner
        if not h:
            return None
        return {"title": _title(h), "hwnd": h, "exe": _exe(_pid(h))}

    def route_note(self, since):
        """route_line, but only when this run injected real input (inputs.last >= since)."""
        if inputs.last[0] < since:
            return ""
        return route_line(self.target_info(), self.foreground_info())

    def _chat_guard(self, w=None):
        """Enter in a chat app sends the message: needs run(..., confirm=True) after asking the user."""
        if self.confirmed:
            return
        for i in (self.foreground_info(), self._info(w or self.resolve())):
            if i and is_chat(i["exe"], i["title"]):
                raise GuardBlocked(f"Enter would go to chat app {i['title']!r} ({i['exe']}): "
                                   "ask the user, then run(..., confirm=True)")

    def windows(self):
        """Top-level windows: hwnd, title, exe, bounds, state."""
        self.check_ghosts()
        fg, out = _u32.GetForegroundWindow(), []
        for h, w in self._wins().items():
            if not w.Name:
                continue
            r = w.BoundingRectangle
            st = ("min (ghost)" if h in self.ghosts else "min" if _u32.IsIconic(h)
                  else "max" if _u32.IsZoomed(h) else "normal")
            out.append(f'hwnd={h} "{_clip(w.Name)}" exe={_exe(_pid(h))} '
                       f'[{r.left},{r.top},{r.right},{r.bottom}] {st}{" foreground" if h == fg else ""}')
        return "\n".join(out)

    def mark(self):
        self.acted = False
        self.before = set(_top_hwnds()) - self.hidden

    def _popups(self, w):
        """Owned dialogs and same-process menus shown as separate top-level windows (fast Win32 filter)."""
        h, pid, out = w.NativeWindowHandle, _pid(w.NativeWindowHandle), []
        for ph in _top_hwnds():
            if ph != h and ph not in self.hidden and not _modal(ph):
                if _u32.GetAncestor(ph, 3) == h or (_pid(ph) == pid and _class_name(ph) == "#32768"):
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
        r = e.CachedBoundingRectangle
        v = lambda pid, d=None: self._v(e, pid, d)
        exp_ok, tog_ok, sel_ok = bool(v(P_EXPAND_OK, False)), bool(v(P_TOGGLE_OK, False)), bool(v(P_SEL_OK, False))
        exp = v(P_EXPAND) if exp_ok else None
        tog = v(P_TOGGLE) if tog_ok else None
        sel = v(P_SELECTED) if sel_ok else None
        val = v(P_VALUE, "") if v(P_VALUE_OK, False) else ""
        rid = v(P_RID, None)
        return {"rid": tuple(rid) if rid else (id(e),),
                "role": role_name(self.ct.get(e.CachedControlType, "CustomControl")),
                "name": e.CachedName or "", "value": str(val or ""),
                "rect": (r.left, r.top, r.right, r.bottom), "focused": bool(e.CachedHasKeyboardFocus),
                "enabled": bool(e.CachedIsEnabled), "selected": bool(sel) if sel is not None else None,
                "checked": {0: "off", 1: "on", 2: "mixed"}.get(tog),
                "expanded": {0: False, 1: True, 2: True}.get(exp),
                "settable": bool(v(P_VALUE_OK, False)) and not v(P_READONLY, True),
                "scrollable": bool(v(P_SCROLL_OK, False)), "invoke": bool(v(P_INVOKE, False)),
                "sel_ok": sel_ok, "toggle_ok": tog_ok, "expand_ok": exp_ok,
                "legacy": bool(v(P_LEGACY_OK, False)),
                "cls": e.CachedClassName or "", "el": e, "children": []}

    def _walk(self, e):
        n = self._node(e)
        kids = e.GetCachedChildren()
        if kids:
            n["children"] = [self._walk(kids.GetElement(i)) for i in range(kids.Length)]
        return n

    def _tree(self, w, ghost=False):
        cr = getattr(self, "cr_ghost", self.cr) if (ghost or w.NativeWindowHandle in self.ghosts) else self.cr
        raw = self._walk(w.Element.BuildUpdatedCache(cr))
        x0, y0, x1, y1 = raw["rect"]
        raw["children"] = _prune_list(raw["children"], max(1, (x1 - x0) * (y1 - y0)))
        return collapse_lists(raw)

    def _snap(self, w):
        """Tree of the window + its popups; assigns ids (snapshot-bound) -> (trees, flat)."""
        h = w.NativeWindowHandle
        self.ensure_ghost(h)
        g = h in self.ghosts
        main = self._tree(w, g)
        if g and self._wake_page(h, main):
            for _ in range(4):
                time.sleep(0.15)
                main = self._tree(w, g)
                if not any(n.get("canvas") for n in flatten(main)):
                    break
        trees = [main] + [self._tree(p, g) for p in self._popups(w)]
        flat = [n for t in trees for n in flatten(t)]
        self.reg.assign(h, flat)
        self.flat[h] = flat
        return trees, flat

    def _wake_page(self, h, tree):
        """Chromium (Chrome, Edge, Brave, Electron apps) builds a page's tree only while it counts its window as
        visible, and a window parked off-screen counts as covered: the page area comes back as one blank canvas
        pane. Minimizing and parking it again gives Chromium that visible moment (never activated). Once per
        window and page title: it also drops the page's own keyboard focus, so it is not repeated while the
        agent works on the same page (a page that is really a canvas, a browser game, stays as it is)."""
        if _class_name(h) != "Chrome_WidgetWin_1" or not any(n.get("canvas") for n in flatten(tree)):
            return False
        woken = self.__dict__.setdefault("woken", set())
        key = (h, _title(h))
        if key in woken:
            return False
        woken.add(key)
        self.unghost(h, minimize=True)
        self.ensure_ghost(h)
        return True

    def observe(self, target=None, mode="tree"):
        """-> dict(text, canvas, hwnd, rect, exe)."""
        w = self.resolve(target)
        self.win = w
        h = w.NativeWindowHandle
        trees, flat = self._snap(w)
        lines = self.reg.lines(flat)
        exe = _exe(_pid(h))
        r = trees[0]["rect"]
        g_tag = " (minimized/background)" if h in self.ghosts else ""
        head = f'window "{_clip(w.Name or "")}" hwnd={h} exe={exe} [{r[0]},{r[1]},{r[2]},{r[3]}]{g_tag}'
        canvas = self.canvas[h] = canvas_like(flatten(trees[0]), r)
        if mode == "diff" and h in self.last:
            body = diff(self.last[h], lines)
        else:
            body = "\n".join(render(t, self.reg) if i == 0 else "popup:\n" + render(t, self.reg, 1)
                             for i, t in enumerate(trees))
            focused = next((self.reg.id_of(n) for n in flat if n["focused"]), None)
            if focused:
                body += f"\nfocused: {focused}"
        self.last[h] = lines
        if canvas:
            body += "\n(canvas/low-a11y window: pixels matter -> observe(mode='shot'|'ocr') or show())"
        return {"text": head + "\n" + body, "canvas": canvas, "hwnd": h, "rect": r, "exe": exe}

    def after_action(self):
        """Validate step: full tree of a new unrelated window, else diff of the target (+popups)."""
        self.check_ghosts()
        try:
            if not self.acted:
                if self._alive(self.win):
                    h = self.win.NativeWindowHandle
                    g_tag = " (minimized/background)" if h in self.ghosts else ""
                    return f'window "{_clip(self.win.Name or "")}" hwnd={h}{g_tag} (no UI action)'
                return "(no UI action)"
            fast = self._alive(self.win) and self.canvas.get(self.win.NativeWindowHandle)  # games/canvases
            time.sleep(0.03 if fast else 0.05)
            cur_hwnds = [h for h in _top_hwnds() if h not in self.hidden and (_title(h) or _modal(h))]
            new_hwnds = [h for h in cur_hwnds if h not in self.before]
            new = [w for h in new_hwnds if (w := self.auto.ControlFromHandle(h))]
            if new and self._alive(self.win):
                owned = [w for w in new if _u32.GetAncestor(w.NativeWindowHandle, 3) == self.win.NativeWindowHandle
                         and not _modal(w.NativeWindowHandle)]  # menus get diffed; a dialog becomes the target
                if len(owned) < len(new):
                    fg = _u32.GetForegroundWindow()
                    self.win = next((w for w in new if w.NativeWindowHandle == fg), new[-1])
                    return cap_lines(self.observe()["text"])
            elif new:
                self.win = new[-1]
                return cap_lines(self.observe()["text"])
            if not self._alive(self.win):
                self.win = None
                return "target window closed\n" + cap_lines(self.observe()["text"])
            if fast:  # a canvas has no useful tree: skip the ~300 ms UIA diff
                return f'window "{_clip(self.win.Name or "")}" (canvas: tree diff skipped, use show() / ocr())'
            return self.observe(mode="diff")["text"]
        finally:
            if getattr(self, "done_flag", False):
                self.release_ghosts()
            self.done_flag = False

    # --- element access (fail closed) ---
    def _rec(self, i):
        rec = self.reg.rec.get(i)
        if rec is None:
            raise StaleTarget(f"unknown id {i}; observe first")
        if i not in self.reg.current.get(rec["hwnd"], ()):
            raise StaleTarget(f"id {i} is not in the latest snapshot; observe again")
        return rec

    def _live(self, rec):
        self.ensure_ghost(rec["hwnd"])
        e = rec["el"]
        try:
            for _ in range(6):
                r = e.CurrentBoundingRectangle
                if r.right > r.left or r.bottom > r.top:
                    break
                time.sleep(0.025)
            return {"role": role_name(self.ct.get(e.CurrentControlType, "CustomControl")),
                    "name": e.CurrentName or "", "rect": (r.left, r.top, r.right, r.bottom)}
        except Exception:
            return None

    def _checked(self, i, need_rect=False):
        rec = self._rec(i)
        live = self._live(rec)
        why = stale_reason(rec, live, need_rect)
        if why:
            raise StaleTarget(f"id {i} {why}; observe again")
        return rec, live

    def _match(self, flat, role, name):
        r = role.lower().replace(" ", "") if role else None
        t = name.lower() if name else None
        hits = [n for n in flat if (not r or n["role"].replace(" ", "") == r) and
                (not t or t in " ".join([n["name"], n["value"], *n.get("extra", [])]).lower())]
        if t:
            hits.sort(key=lambda n: n["name"].lower() != t)  # exact names first
        return hits

    def find(self, role=None, name=None, raw=False, fresh=False):
        """Search the target window (+popups, + windows opened by this action). Uses the latest
        snapshot first (hits are re-validated live before any action), then a fresh one."""
        w = self.resolve()
        h = w.NativeWindowHandle
        hits = []
        if not fresh and h in self.flat:
            hits = [n for n in self._match(self.flat[h], role, name) if self.reg.id_of(n) in self.reg.current[h]]
        if not hits:
            _, flat = self._snap(w)
            hits = self._match(flat, role, name)
        if not hits:
            for h, x in self._wins().items():
                if h not in self.before and h != w.NativeWindowHandle:
                    _, f2 = self._snap(x)
                    hits = self._match(f2, role, name)
                    if hits:
                        self.win = x
                        break
        ids = [self.reg.id_of(n) for n in hits]
        if raw:
            return ids
        return "\n".join(node_line(i, n) for i, n in zip(ids, hits)) or "(none)"

    def _id(self, i, name, role):
        if i is not None:
            return i
        ids = self.find(role=role, name=name, raw=True)
        if not ids:
            raise LookupError(f"no element name={name!r} role={role!r}")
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
        if _in_front(h):
            return
        _may_take_front()
        inputs.touch()  # stealing the foreground is real input: shared-mode guard applies
        if _u32.IsIconic(h):
            _u32.ShowWindow(h, 9)  # SW_RESTORE
        if not _u32.SetForegroundWindow(h):
            zoomed = _u32.IsZoomed(h)
            _u32.ShowWindow(h, 6)                    # SW_MINIMIZE: lifts the foreground lock
            _u32.ShowWindow(h, 3 if zoomed else 9)   # SW_MAXIMIZE / SW_RESTORE
        time.sleep(0.25)
        fg = _u32.GetForegroundWindow()
        if fg != h and _u32.GetAncestor(fg, 3) != h:
            raise RuntimeError(f"could not bring {w.Name!r} to front; input not sent")

    def detach_tab(self, rec, live):
        """Detach an unselected browser tab into its own minimized/background Ghost window so the user's
        active browser window never switches away from the tab they are viewing."""
        h = rec["hwnd"]
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        before_hwnds = set(_top_hwnds())
        pt = ctypes.wintypes.POINT(cx, cy)
        _u32.ScreenToClient(h, ctypes.byref(pt))
        lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
        _u32.PostMessageW(h, 0x0204, 0x0002, lp)  # WM_RBUTTONDOWN (does not select the tab in Chromium)
        _u32.PostMessageW(h, 0x0205, 0, lp)       # WM_RBUTTONUP
        w = self.auto.ControlFromHandle(h)
        popup = None
        t_end = time.perf_counter() + 0.4
        while time.perf_counter() < t_end:
            ps = self._popups(w)
            if ps:
                popup = ps[0]
                try:
                    _dwm.DwmSetWindowAttribute(popup.NativeWindowHandle, 13, ctypes.byref(ctypes.c_int(1)), 4)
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
            _u32.PostMessageW(popup.NativeWindowHandle, 0x0100, 0x1B, 0)  # VK_ESCAPE
            return False
        self._ctl(move_item).GetInvokePattern().Invoke(waitTime=0)
        h_new = None
        t_end = time.perf_counter() + 1.2
        while time.perf_counter() < t_end:
            cur = set(_top_hwnds()) - before_hwnds - self.hidden
            new_br = [x for x in cur if _class_name(x).startswith("Chrome_WidgetWin_") and _title(x)]
            if new_br:
                h_new = new_br[0]
                try:
                    _dwm.DwmSetWindowAttribute(h_new, 3, ctypes.byref(ctypes.c_int(1)), 4)
                    _dwm.DwmSetWindowAttribute(h_new, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
                break
            time.sleep(0.003)
        if not h_new:
            return False
        wp0 = _WP(ctypes.sizeof(_WP))
        _u32.GetWindowPlacement(h_new, ctypes.byref(wp0))
        if _u32.IsZoomed(h_new):
            wp0.flags |= 2
        wp0.showCmd = 2
        self.ghosts[h_new] = wp0
        self.detached[h_new] = {"orig": h, "tab": rec["name"]}  # reattach_tabs() moves it back on done()
        _u32.ShowWindow(h_new, 6)  # SW_MINIMIZE: hands foreground right back to user's window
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
                    _dwm.DwmSetWindowAttribute(ps[0].NativeWindowHandle, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
                return ps[0]
            time.sleep(0.005)
        return None

    def _tabs(self, h, ghost=False):
        return [n for n in flatten(self._tree(self.auto.ControlFromHandle(h), ghost)) if n["role"] == "tab item"]

    def reattach_tabs(self):
        """Move every tab that click() detached back into the browser window it came from (at the end of its tab
        strip) and give the user back the tab they had active there. Called by done(). Returns a short report."""
        notes = []
        for h_new, info in list(self.detached.items()):
            if not _u32.IsWindow(h_new):
                self.detached.pop(h_new, None)
                continue
            if not _u32.IsWindow(info["orig"]):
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
        sel = next((i for i, n in enumerate(self._tabs(orig)) if n.get("selected")), None)
        self.ensure_ghost(h_new)
        mine = self._tabs(h_new, ghost=True)
        if not mine:
            return False
        x0, y0, x1, y1 = mine[0]["rect"]
        pt = ctypes.wintypes.POINT((x0 + x1) // 2, (y0 + y1) // 2)
        _u32.ScreenToClient(h_new, ctypes.byref(pt))
        lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
        _u32.PostMessageW(h_new, 0x0204, 0x0002, lp)  # WM_RBUTTONDOWN / UP: the tab's context menu
        _u32.PostMessageW(h_new, 0x0205, 0, lp)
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
            i = window_entry([n["name"] for n in dests], _title(orig))
            if i is None:
                return False
            self._ctl(dests[i]).GetInvokePattern().Invoke(waitTime=0)
            done = True
        finally:
            if not done:
                for ph in reversed(opened):
                    _u32.PostMessageW(ph, 0x0100, 0x1B, 0)  # VK_ESCAPE closes what we opened
        end = time.perf_counter() + 2.0
        while _u32.IsWindow(h_new) and time.perf_counter() < end:
            time.sleep(0.02)
        if _u32.IsWindow(h_new):
            return False
        self.ghosts.pop(h_new, None)
        if sel is not None:
            end = time.perf_counter() + 1.0
            while time.perf_counter() < end:
                tabs = self._tabs(orig)
                if sel < len(tabs) and len(tabs) > sel + 1 and tabs[-1].get("selected"):
                    x0, y0, x1, y1 = tabs[sel]["rect"]
                    inputs.vclick_at((x0 + x1) // 2, (y0 + y1) // 2, hwnd=orig)
                    break
                if sel < len(tabs) and tabs[sel].get("selected"):
                    break
                time.sleep(0.05)
        return True

    # --- actions (REPL helpers) ---
    def click(self, id=None, name=None, role=None, button="left", double=False, real=False):
        """Act on an element in background via UIA patterns or the agent's own virtual mouse cursor
        (real=True forces foreground + physical SendInput)."""
        self.stop()
        self.acted = True
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        if risky(rec["name"]) and not self.confirmed:
            raise GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        ch_hwnd = inputs._child_target(rec["hwnd"], cx, cy)
        is_chrome = _class_name(ch_hwnd).startswith("Chrome_WidgetWin_")
        if button == "left" and not double and not real and inputs.virtual and is_chrome:
            if rec["role"] == "tab item" and not rec.get("selected") and not _u32.IsIconic(rec["hwnd"]) and rec["hwnd"] not in self.ghosts:
                wr = ctypes.wintypes.RECT()
                _u32.GetWindowRect(rec["hwnd"], ctypes.byref(wr))
                if y0 - wr.top < 90 and self.detach_tab(rec, live):
                    return
        if button == "left" and not double and not real:
            if not (inputs.virtual and is_chrome and rec["role"] in ("tab item", "data item", "list item")):
                ctl = self._ctl(rec)
                if rec.get("invoke"):
                    try:
                        inputs.notify_click(cx, cy, button)
                        ctl.GetInvokePattern().Invoke(waitTime=0)
                        return
                    except Exception:
                        pass
                if rec.get("legacy") and not is_chrome and rec["role"] in ("tab item", "hyperlink", "button", "menu item", "split button"):
                    try:
                        inputs.notify_click(cx, cy, button)
                        ctl.GetLegacyIAccessiblePattern().DoDefaultAction(waitTime=0)
                        return
                    except Exception:
                        pass
                if rec.get("toggle_ok") and rec["role"] in ("check box", "radio button"):
                    try:
                        inputs.notify_click(cx, cy, button)
                        ctl.GetTogglePattern().Toggle(waitTime=0)
                        return
                    except Exception:
                        pass
                if rec.get("sel_ok") and not is_chrome and rec["role"] in ("radio button", "tree item", "tab item", "list item"):
                    try:
                        inputs.notify_click(cx, cy, button)
                        ctl.GetSelectionItemPattern().Select(waitTime=0)
                        return
                    except Exception:
                        pass
        why = stale_reason(rec, live, need_rect=True)
        if why:
            raise StaleTarget(f"id {i} {why}; observe again")
        if inputs.virtual and not real:
            inputs.vclick_at(cx, cy, button, 2 if double else 1, hwnd=rec["hwnd"])
            return
        self._front(self._top_of(rec))
        inputs.click_at(cx, cy, button, 2 if double else 1, real=True)

    def dclick(self, id=None, **kw):
        self.click(id, double=True, **kw)

    def rclick(self, id=None, **kw):
        self.click(id, button="right", **kw)

    def set_value(self, id=None, value="", name=None, role=None):
        self.acted = True
        rec, _ = self._checked(self._id(id, name, role))
        if not rec.get("settable"):
            raise ValueError(f"id {id} is not settable")
        self._set_text(rec, value)

    def _set_text(self, rec, text):
        """Replace a field's text without bringing its window up. UIA SetValue on a Win32 edit activates the window
        (measured: Notepad jumped in front of the user's), so in background mode a Win32 edit gets EM_SETSEL(all) and
        WM_CHAR (also keeps undo and the modified flag). Anything else gets SetValue, and if that pulled its window
        up, the user's window gets the foreground back."""
        ctl = self._ctl(rec)
        eh = ctl.NativeWindowHandle if inputs.virtual else 0
        if eh and _class_name(eh) in inputs.EDIT_CLASSES:
            inputs._u32.SendMessageTimeoutW(eh, 0x00B1, 0, -1, 0x0002, 300, None)  # EM_SETSEL all, SMTO_ABORTIFHUNG
            inputs.vtext(text, hwnd=eh)
            return
        fg0 = _u32.GetForegroundWindow()
        ctl.GetValuePattern().SetValue(text, waitTime=0)
        if inputs.virtual and not inputs.consent and _user_window(fg0) and _u32.GetForegroundWindow() != fg0:
            _give_foreground(fg0)

    def action(self, id=None, what="invoke", name=None, role=None):
        """Semantic action: invoke | toggle | select | expand | collapse | scroll_into_view | focus."""
        self.acted = True
        rec, _ = self._checked(self._id(id, name, role))
        c = self._ctl(rec)
        if what == "focus":
            if not _in_front(rec["hwnd"]):
                _may_take_front()  # UIA SetFocus brings the window to the front
            return c.SetFocus()
        get, meth = {"invoke": ("GetInvokePattern", "Invoke"), "toggle": ("GetTogglePattern", "Toggle"),
                     "select": ("GetSelectionItemPattern", "Select"),
                     "expand": ("GetExpandCollapsePattern", "Expand"),
                     "collapse": ("GetExpandCollapsePattern", "Collapse"),
                     "scroll_into_view": ("GetScrollItemPattern", "ScrollIntoView")}[what]
        p = getattr(c, get)()
        if not p:
            raise ValueError(f"element does not support {what}")
        m = getattr(p, meth)
        return m() if what == "scroll_into_view" else m(waitTime=0)

    def type(self, text, id=None, name=None, role=None, enter=False, real=False):
        """With a target: SetValue if settable (instant, background) else background virtual click + WM_CHAR.
        Without: background virtual keystrokes into the target window (real=True forces foreground + SendInput).
        enter=True in a chat app (CHAT_APPS) needs confirm=True: Enter sends the message."""
        self.acted = True
        w, rec, live = None, None, None
        if id is not None or name is not None:
            rec, live = self._checked(self._id(id, name, role))
            w = self._top_of(rec)
        if enter:
            self._chat_guard(w)  # before anything is typed or set
        if w is not None:
            h = rec["hwnd"]
            x0, y0, x1, y1 = live["rect"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            inputs.notify_move(cx, cy)
            ch_hwnd = inputs._child_target(h, cx, cy)
            is_chrome = _class_name(ch_hwnd).startswith("Chrome_WidgetWin_")
            if rec.get("settable") and not (inputs.virtual and not real and is_chrome):
                try:
                    if enter and inputs.virtual and not real:
                        inputs.vclick_at(cx, cy, hwnd=h)
                    self._set_text(rec, text)
                    if enter:
                        if inputs.virtual and not real:
                            time.sleep(0.03)
                            inputs.vkey("enter", hwnd=h)
                        else:
                            self._front(w)
                            inputs.press("enter")
                    return
                except Exception:
                    pass
            if inputs.virtual and not real:
                inputs.vclick_at(cx, cy, hwnd=h)
                time.sleep(0.04)
                inputs.vtext(text, hwnd=h)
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
            inputs.vtext(text, hwnd=h)
            if enter:
                inputs.vkey("enter", hwnd=h)
            return
        self._front(w)
        inputs.text(text)
        if enter:
            inputs.press("enter")

    def key(self, spec, times=1, real=False):
        """Shortcut or key into the target window: key('ctrl+s'), key('enter', times=3). Works in background
        by default (real=True forces foreground + scan codes).
        Enter / ctrl+enter in a chat app (CHAT_APPS) needs confirm=True: it sends the message."""
        self.acted = True
        if isinstance(spec, str) and spec.lower().split("+")[-1] in ("enter", "return"):
            self._chat_guard()
        if inputs.virtual and not real:
            w = self.resolve()
            if not self._browser_key(w, spec, times):
                inputs.vkey(spec, times=times, hwnd=w.NativeWindowHandle)
            return
        self._front()
        inputs.press(spec, times)

    def _browser_key(self, w, spec, times=1):
        """A browser only obeys its own shortcuts (new/close/next tab, reload, back) while its window is active,
        so in the background key('ctrl+t') would do nothing: do it on the browser's own buttons and tabs with the
        virtual mouse instead (no focus change). Page shortcuts (ctrl+a/c/v, a web app's ctrl+s) still go as keys."""
        act = browser_action(spec) if isinstance(spec, str) else None
        h = w.NativeWindowHandle
        if act is None or not _class_name(h).startswith("Chrome_WidgetWin_") or _exe(w.ProcessId).lower() not in BROWSERS:
            return False
        kind, arg = act
        center = lambda n: ((n["rect"][0] + n["rect"][2]) // 2, (n["rect"][1] + n["rect"][3]) // 2)
        for k in range(times):
            if k:
                time.sleep(0.15)  # let the tab strip update before the next one
            nodes = flatten(self._tree(w, h in self.ghosts))
            tabs = [n for n in nodes if n["role"] == "tab item"]
            sel = next((i for i, t in enumerate(tabs) if t.get("selected")), None)
            target = None
            if kind == "button":
                target = next((n for n in nodes if n["role"] == "button" and n["name"].strip().lower() in _BTN[arg]), None)
            elif kind == "close_tab" and sel is not None:
                r = tabs[sel]["rect"]
                target = next((n for n in nodes if n["role"] == "button" and n["name"].strip().lower() in _BTN["close"]
                               and r[0] <= center(n)[0] <= r[2] and r[1] <= center(n)[1] <= r[3]), None)
            elif kind == "tab" and tabs:
                i = {"next": ((sel or 0) + 1) % len(tabs), "prev": ((sel or 0) - 1) % len(tabs),
                     "last": len(tabs) - 1}.get(arg, arg)
                target = tabs[i] if isinstance(i, int) and 0 <= i < len(tabs) else None
            if target is None:
                if k == 0:
                    return False  # not found (other language, odd layout): send the keys as asked
                break
            inputs.vclick_at(*center(target), hwnd=h)
        return True

    def menu(self, *path, target=None):
        """Run a classic Win32 menu command by its item names, e.g. menu("Archivo", "Abrir..."): reads the window's
        menu bar and posts WM_COMMAND, so it needs no focus, no visible menu and no locale-dependent shortcut
        (works on a covered or minimized window). Names match ignoring '&', the shortcut text and case (a prefix
        is enough). Returns the command text. Raises LookupError when the window has no such menu."""
        if not path:
            raise ValueError('menu() needs the item names, e.g. menu("File", "Open...")')
        h = self.resolve(target).NativeWindowHandle
        menu, item_id, label = _mu.GetMenu(h), None, ""
        if not menu:
            raise LookupError(f"window {h} has no classic menu bar; use click(name=..., role='menu item')")
        for depth, want in enumerate(path):
            want_c = _menu_text(want)
            items = []
            for i in range(_mu.GetMenuItemCount(menu)):
                buf = ctypes.create_unicode_buffer(256)
                _mu.GetMenuStringW(menu, i, buf, 256, 0x400)  # MF_BYPOSITION
                items.append((i, buf.value))
            hit = (next((x for x in items if _menu_text(x[1]) == want_c), None)
                   or next((x for x in items if want_c and _menu_text(x[1]).startswith(want_c)), None))
            if hit is None:
                raise LookupError(f"no menu item {want!r}; items: {[_menu_text(t) for _, t in items if t]}")
            label = hit[1]
            if depth < len(path) - 1:
                menu = _mu.GetSubMenu(menu, hit[0])
                if not menu:
                    raise LookupError(f"menu item {want!r} has no submenu")
            else:
                item_id = _mu.GetMenuItemID(menu, hit[0])
                if item_id in (0, 0xFFFFFFFF):
                    raise LookupError(f"menu item {want!r} opens a submenu; name its item too")
        if risky(_menu_text(label)) and not self.confirmed:
            raise GuardBlocked(f"menu {label!r} is risky: ask the user, then run(..., confirm=True)")
        self.acted = True
        if not _mu.PostMessageW(h, 0x0111, item_id, 0):  # WM_COMMAND, as the menu itself would send
            raise RuntimeError(f"could not post the menu command to window {h}")
        return _menu_text(label)

    def scroll(self, id=None, dir="down", n=3, name=None, role=None, real=False):
        self.acted = True
        rec, live = self._checked(self._id(id, name, role))
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if inputs.virtual and not real:
            inputs.vwheel(n if dir == "up" else -n, cx, cy, hwnd=rec["hwnd"])
            return
        inputs.move(cx, cy, real=True)
        inputs.wheel(n if dir == "up" else -n, real=True)

    def wait_for(self, name, role=None, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            self.stop()
            ids = self.find(role=role, name=name, raw=True, fresh=True)
            if ids:
                return ids[0]
            time.sleep(0.15)
        raise TimeoutError(f"{name!r} not found in {timeout}s")

    def focus(self, target=None, hwnd=None, title=None):
        """Bring a window to front and target it: focus(hwnd=...), focus(title=...) or positional."""
        self.acted = True
        w = self.resolve(hwnd if hwnd is not None else title if title is not None else target)
        if not _in_front(w.NativeWindowHandle):
            _may_take_front()  # before un-minimizing: refused means the window stays where it was
        self.unghost(w.NativeWindowHandle, minimize=False)
        self._front(w)
        self.win = w
        return w.Name

    def app(self, cmd, title=None, timeout=15.0, background=False):
        """Launch a program / path / URI (e.g. shell:AppsFolder\\<AUMID>) and target its window."""
        self.acted = True
        before = set(_top_hwnds()) - self.hidden
        fg0 = _u32.GetForegroundWindow()
        keep = inputs.virtual and not inputs.consent and _user_window(fg0)  # the user's game/video/work stays in front
        if re.match(r"^[a-z][a-z0-9+.-]*:(?![\\/])", cmd, re.I):
            os.startfile(cmd)  # URI / shell: activation runs outside our process tree
        else:
            self._spawn(f'"{cmd}"' if os.path.exists(cmd) else cmd, show=7 if background else 4 if keep else None)
        end = time.time() + timeout
        while time.time() < end:
            self.stop()
            time.sleep(0.2)
            new = [w for h, w in self._wins().items() if h not in before and self._usable(w)
                   and (not title or title.lower() in (w.Name or "").lower())]
            if new:
                w = new[0]
                self._guard(w)
                note = ""
                if background:
                    self.minimize(w.NativeWindowHandle)
                if keep:
                    note = self._keep_front(fg0, w.NativeWindowHandle)
                elif background:
                    pass
                elif not inputs.virtual:
                    try:
                        self._front(w)
                    except Exception as e:  # keep going (the window exists) but say it is not in front
                        note = f" (not brought to front: {e})"
                self.win = w
                self.before = set(_top_hwnds()) - self.hidden
                return w.Name + note
        raise TimeoutError(f"no new window after launching {cmd!r}")

    def wait_window(self, title=None, exe=None, timeout=30.0):
        """Block until a top-level window matching title substring and/or exe name exists, then target it."""
        t, e, end = (title or "").lower(), (exe or "").lower(), time.time() + timeout
        while time.time() < end:
            self.stop()
            for w in self._wins().values():
                try:
                    ok = self._usable(w) and t in (w.Name or "").lower() and (not e or _exe(w.ProcessId).lower() == e)
                except Exception:
                    continue
                if ok:
                    self._guard(w)
                    self.win = w
                    return w.Name
            time.sleep(0.25)
        raise TimeoutError(f"no window title~{title!r} exe={exe!r} after {timeout}s")

    def _keep_front(self, fg0, h):
        """app() opened a window while the user has another one in front (a game, a video, their work): if the new
        window took the foreground, hand it back; if it shows on top, put it right behind the user's window."""
        time.sleep(0.15)
        if _u32.IsWindow(fg0) and _u32.GetForegroundWindow() != fg0:
            _give_foreground(fg0)
        if _u32.IsWindow(h) and not _u32.IsIconic(h):
            _u32.SetWindowPos(h, fg0, 0, 0, 0, 0, 0x0013)  # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE: just behind it
        if _u32.GetForegroundWindow() != fg0:
            return f" (it took the screen from the user's {_title(fg0)!r}: could not give it back)"
        return " (opened behind the user's window: work on it in the background)"

    @staticmethod
    def _spawn(cmd, show=None):
        """Launch outside our process tree: MCP clients put the server in a kill-on-close job, so
        a plain child app would die (unsaved work included) when the session ends. Never inherit
        our stdio either: under MCP stdio it would corrupt/hold the protocol pipe.
        show: nCmdShow for the app's first window (4 SW_SHOWNOACTIVATE, 7 SW_SHOWMINNOACTIVE); apps may ignore it."""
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
        try:  # shell syntax WMI can't run: best effort breakaway
            subprocess.Popen(cmd, shell=True, **io, creationflags=subprocess.DETACHED_PROCESS
                             | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError:
            subprocess.Popen(cmd, shell=True, **io, creationflags=subprocess.DETACHED_PROCESS)

    def sh(self, cmd, timeout=30):
        if not self.confirmed:
            raise GuardBlocked("sh() runs shell commands: ask the user, then run(..., confirm=True)")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()[:2000]

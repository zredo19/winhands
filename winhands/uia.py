"""UI Automation: Codex-style window trees (pure formatting logic + live desktop helpers).

One BuildUpdatedCache call fetches the whole window subtree (TreeScope=Subtree, filtered to
the control view and on-screen elements); pure functions prune, collapse and render it.
Element ids are bound to the latest snapshot of their window: acting on an id re-reads the
live element and fails closed (StaleTarget) if it vanished or changed.
"""
import atexit, collections, contextlib, ctypes, ctypes.wintypes, json, logging, os, pathlib, re, shutil, subprocess, sys, threading, time, weakref
try:
    import winreg
except ImportError:
    winreg = None

from . import inputs

logging.getLogger("comtypes").setLevel(logging.WARNING)

MAX_NAME = 60
SHOW_LINES = int(os.environ.get("WINHANDS_SHOW_LINES", "180"))
INTERACTIVE = {"button", "check box", "combo box", "edit", "hyperlink", "list item", "menu item",
               "radio button", "slider", "spinner", "tab item", "tree item", "data item",
               "split button", "document", "header item"}
DROP = {"scroll bar", "thumb", "separator", "tool tip"}
CANVAS_ROLES = {"pane", "custom", "image", "document", "group"}
CONTAINERS = {"pane", "tool bar", "tab", "group", "custom", "menu bar", "status bar", "title bar",
              "list", "tree", "table", "header", "window"}
SHELL_HOSTS = {"shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe"}  # toasts, flyouts
RISKY = re.compile(r"\b(enviar|send|comprar|buy|pagar|pay|purchase|checkout|eliminar|delete|remove|"
                   r"instalar|install|permitir|allow|transferir|transfer|place order|suscribir|subscribe|"
                   r"publicar|publish)\b", re.I)
NON_RISKY_CLICK_ROLES = frozenset({"edit", "document", "text", "spinner", "slider", "combo box",
                                   "pane", "group", "window", "tab item", "tree item"})
_PATTERN_IDS = {
    "GetInvokePattern": 10000, "GetSelectionPattern": 10001, "GetValuePattern": 10002,
    "GetScrollPattern": 10004, "GetExpandCollapsePattern": 10005, "GetSelectionItemPattern": 10010,
    "GetTogglePattern": 10015, "GetScrollItemPattern": 10017, "GetLegacyIAccessiblePattern": 10018,
}


def _get_pattern(ctl, method):
    """Fetch a UIA pattern via its uiautomation helper method or generic GetPattern(id) fallback
    (e.g. EditControl/ButtonControl lack GetScrollItemPattern() in Python even though UIA exposes ScrollItemPattern)."""
    fn = getattr(ctl, method, None)
    if fn is not None:
        return fn()
    pid = _PATTERN_IDS.get(method)
    get_p = getattr(ctl, "GetPattern", None) if pid is not None else None
    return get_p(pid) if get_p is not None else None


# Enter in these sends a message: type(enter=True) / key('enter') need run(..., confirm=True).
# Matched against the exe name and the window title (WhatsApp Web lives in a browser title).
CHAT_APPS = re.compile(r"discord|whatsapp|telegram|slack|teams|signal|messenger", re.I)


class StaleTarget(Exception):
    """The element changed or disappeared since the snapshot: observe again."""


class GuardBlocked(Exception):
    """Risky action needs run(..., confirm=True) after asking the user."""


class WindowBusy(RuntimeError):
    """Another live winhands session holds the exclusive lock on this window or clipboard."""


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
    if node["name"] and node["role"] != "text":
        node["children"] = [c for c in node["children"] if not (_is_text_leaf(c) and c["name"] == node["name"])]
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


def _top_docs(node):
    """Top-level document nodes in a window tree (excludes nested iframes inside a document)."""
    if node["role"] == "document":
        return [node]
    out = []
    for c in node["children"]:
        out.extend(_top_docs(c))
    return out


def _active_doc(tree):
    """Pick the active tab's top-level document when Chromium/Brave keeps inactive tabs' documents in UIA."""
    docs = _top_docs(tree)
    if not docs:
        return None
    if len(docs) == 1:
        return docs[0]
    wtitle = (tree.get("name") or "").lower()
    wy = tree["rect"][1]

    def score(item):
        i, d = item
        name = (d.get("name") or "").lower()
        title_hit = 1 if (name and name in wtitle) else 0
        focused = 1 if any(n.get("focused") for n in flatten(d)) else 0
        below_chrome = 1 if d["rect"][1] > wy + 40 else 0
        return (title_hit, focused, below_chrome, i)

    return max(enumerate(docs), key=score)[1]


def _needs_wake(tree):
    """True when a covered Chromium window's active tab hasn't populated its AX document tree yet."""
    active = _active_doc(tree)
    if active is not None:
        return not active["children"]
    nodes = flatten(tree)
    if any(n.get("canvas") for n in nodes):
        return True
    # Browser window showing only chrome/address bar/tabs with NO document node at all (e.g. blank occluded reload)
    return any(n["role"] == "tab item" or (n["role"] == "edit" and Desk._is_address_bar(n)) for n in nodes)


def _has_doc(node):
    return (node["role"] == "document" and (bool(node["children"]) or bool(node["name"]))) or any(
        _has_doc(c) for c in node["children"])


def trim_browser_chrome(tree):
    """Display-only trim for a browser window with a web document: keep the address bar, tab strip, new-tab
    button and the active tab's document subtree; omit static toolbar/bookmark clutter and inactive-tab
    cached documents. All nodes remain in Registry/flat."""
    if not _has_doc(tree):
        return tree
    active = _active_doc(tree)
    new_tab = _BTN["new_tab"]

    def keep(n):
        if n["role"] == "document":
            return [n] if (active is None or n is active) else []
        if n["role"] == "tab item":
            return [{**n, "children": []}]
        if n["role"] == "edit":
            return [n]
        if n["role"] == "button" and n["name"].strip().lower() in new_tab:
            return [n]
        out = []
        for c in n["children"]:
            out.extend(keep(c))
        return out

    kept = []
    for c in tree["children"]:
        kept.extend(keep(c))
    return {**tree, "children": kept}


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
    if need_rect:
        ro, lo = rec.get("win_origin"), live.get("win_origin")
        if ro and lo:
            r1 = (rec["rect"][0] - ro[0], rec["rect"][1] - ro[1], rec["rect"][2] - ro[0], rec["rect"][3] - ro[1])
            r2 = (live["rect"][0] - lo[0], live["rect"][1] - lo[1], live["rect"][2] - lo[0], live["rect"][3] - lo[1])
        else:
            r1, r2 = rec["rect"], live["rect"]
        if any(abs(a - b) > 4 for a, b in zip(r1, r2)):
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
_mk = ctypes.WinDLL("kernel32", use_last_error=True)
_W = ctypes.wintypes
for _f, _a, _r in ((_mu.GetMenu, (_W.HWND,), _W.HMENU), (_mu.GetSubMenu, (_W.HMENU, ctypes.c_int), _W.HMENU),
                   (_mu.GetMenuItemCount, (_W.HMENU,), ctypes.c_int),
                   (_mu.GetMenuItemID, (_W.HMENU, ctypes.c_int), _W.UINT),
                   (_mu.GetMenuStringW, (_W.HMENU, _W.UINT, _W.LPWSTR, ctypes.c_int, _W.UINT), ctypes.c_int),
                   (_mu.PostMessageW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), _W.BOOL),
                   (_mu.SetWindowPos, (_W.HWND, _W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, _W.UINT), _W.BOOL),
                   (_mu.OpenClipboard, (_W.HWND,), _W.BOOL), (_mu.CloseClipboard, (), _W.BOOL),
                   (_mu.EmptyClipboard, (), _W.BOOL), (_mu.IsClipboardFormatAvailable, (_W.UINT,), _W.BOOL),
                   (_mu.GetClipboardData, (_W.UINT,), ctypes.c_void_p),
                   (_mu.SetClipboardData, (_W.UINT, ctypes.c_void_p), ctypes.c_void_p),
                   (_mu.EnumClipboardFormats, (_W.UINT,), _W.UINT),
                   (_mu.GetClipboardFormatNameW, (_W.UINT, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
                   (_mu.RegisterClipboardFormatW, (_W.LPCWSTR,), _W.UINT),
                   (_mk.GlobalAlloc, (_W.UINT, ctypes.c_size_t), ctypes.c_void_p),
                   (_mk.GlobalSize, (ctypes.c_void_p,), ctypes.c_size_t),
                   (_mk.GlobalLock, (ctypes.c_void_p,), ctypes.c_void_p),
                   (_mk.GlobalUnlock, (ctypes.c_void_p,), _W.BOOL),
                   (_mk.GlobalFree, (ctypes.c_void_p,), ctypes.c_void_p),
                   (_mk.CreateMutexW, (ctypes.c_void_p, _W.BOOL, _W.LPCWSTR), ctypes.c_void_p),
                   (_mk.WaitForSingleObject, (ctypes.c_void_p, _W.DWORD), _W.DWORD),
                   (_mk.ReleaseMutex, (ctypes.c_void_p,), _W.BOOL),
                   (_mk.CloseHandle, (ctypes.c_void_p,), _W.BOOL)):
    _f.argtypes, _f.restype = _a, _r


_U32_ORIG = _u32


def _slot_behind(h, after, x=0, y=0, w=0, hp=0, flags=0x0013):
    """Slot `h` behind `after` without ever promoting a non-topmost window into WS_EX_TOPMOST.
    In Win32, SetWindowPos(h, after, ...) silently sets WS_EX_TOPMOST on `h` whenever `after` is topmost,
    which traps normal windows behind it and breaks taskbar switching."""
    if not h or not getattr(_u32, "IsWindow", lambda _: 1)(h):
        return
    h_top = bool(getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -20) & 0x0008)
    a_top = (bool(after) and after not in (0, 1, -1, -2)
             and bool(getattr(_u32, "GetWindowLongW", lambda *a: 0)(after, -20) & 0x0008))
    if a_top and not h_top:
        after = -2  # HWND_NOTOPMOST: stays behind topmost `after` without inheriting WS_EX_TOPMOST
    if _u32 is _U32_ORIG:
        _mu.SetWindowPos(h, after, x, y, w, hp, flags)
    else:
        getattr(_u32, "SetWindowPos", lambda *a: 0)(h, after, x, y, w, hp, flags)


_CLIP_STANDARD_HGLOBAL = frozenset({1, 7, 8, 13, 15, 16, 17})  # TEXT, OEMTEXT, DIB, UNICODETEXT, HDROP, LOCALE, DIBV5
_CLIP_SKIP_NAMES = frozenset({"DataObject", "Ole Private Data", "Embed Source", "Embedded Object",
                              "Link Source", "ObjectLink", "OwnerLink"})
_CLIP_MAX_FORMAT_BYTES = 32 * 1024 * 1024
_CLIP_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_CLIP_MUTEX_NAME = "Local\\winhands-clipboard"
_CLIP_HISTORY_FORMATS = None


def _clip_history_formats():
    global _CLIP_HISTORY_FORMATS
    if _CLIP_HISTORY_FORMATS is None:
        _CLIP_HISTORY_FORMATS = (
            (_mu.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing"), b"\x01\x00\x00\x00"),
            (_mu.RegisterClipboardFormatW("CanIncludeInClipboardHistory"), b"\x00\x00\x00\x00"),
            (_mu.RegisterClipboardFormatW("CanUploadToCloudClipboard"), b"\x00\x00\x00\x00"),
        )
    return _CLIP_HISTORY_FORMATS


def _clip_put_bytes(fmt, raw):
    if not fmt or not raw:
        return False
    h = _mk.GlobalAlloc(0x0002, len(raw))  # GMEM_MOVEABLE
    if not h:
        return False
    p = _mk.GlobalLock(h)
    if not p:
        _mk.GlobalFree(h)
        return False
    try:
        ctypes.memmove(p, raw, len(raw))
    finally:
        _mk.GlobalUnlock(h)
    if not _mu.SetClipboardData(fmt, h):
        _mk.GlobalFree(h)
        return False
    return True


def _clip_format_name(fmt):
    buf = ctypes.create_unicode_buffer(256)
    n = _mu.GetClipboardFormatNameW(fmt, buf, 256)
    return buf.value[:n] if n > 0 else ""


@contextlib.contextmanager
def _clip_lock(timeout=5.0, stop=None, name=None):
    """Cross-process Windows named mutex around clipboard read/write/restore so concurrent winhands
    sessions never cross-contaminate copy()/paste() data. Auto-recovers on WAIT_ABANDONED."""
    hm = _mk.CreateMutexW(None, False, name or _CLIP_MUTEX_NAME)
    if not hm:
        yield
        return
    acquired = False
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while True:
            if stop:
                stop()
            rem_ms = max(0, min(50, int((deadline - time.monotonic()) * 1000)))
            rc = _mk.WaitForSingleObject(hm, rem_ms)
            if rc in (0, 0x00000080):  # WAIT_OBJECT_0 | WAIT_ABANDONED
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise WindowBusy("clipboard is busy (another winhands session is copying/pasting)")
        yield
    finally:
        if acquired:
            _mk.ReleaseMutex(hm)
        _mk.CloseHandle(hm)


def _open_clip():
    for _ in range(6):
        if _mu.OpenClipboard(None):
            return True
        time.sleep(0.01)
    return False


def _clip_get():
    """Current CF_UNICODETEXT clipboard text, or None if unavailable / non-text."""
    if not _mu.IsClipboardFormatAvailable(13) or not _open_clip():
        return None
    try:
        h = _mu.GetClipboardData(13)
        if not h:
            return None
        p = _mk.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            _mk.GlobalUnlock(h)
    finally:
        _mu.CloseClipboard()


def _clip_set(text):
    """Write text to the Windows clipboard (CF_UNICODETEXT)."""
    if not _open_clip():
        raise OSError("could not open Windows clipboard")
    try:
        data = (str(text) + "\x00").encode("utf-16-le")
        _mu.EmptyClipboard()
        if not _clip_put_bytes(13, data):
            raise OSError("SetClipboardData failed")
    finally:
        _mu.CloseClipboard()


_CLIP_GET_ORIG = _clip_get
_CLIP_SET_ORIG = _clip_set


def _clip_set_transient(text):
    """Write temporary clipboard text excluded from Windows Clipboard History (Win+V) and Cloud Clipboard."""
    if _clip_set is not _CLIP_SET_ORIG:
        _clip_set(text)
        return
    if not _open_clip():
        raise OSError("could not open Windows clipboard")
    try:
        data = (str(text) + "\x00").encode("utf-16-le")
        _mu.EmptyClipboard()
        if not _clip_put_bytes(13, data):
            raise OSError("SetClipboardData failed")
        for fmt, raw in _clip_history_formats():
            _clip_put_bytes(fmt, raw)
    finally:
        _mu.CloseClipboard()


def _clip_save():
    """Snapshot all copyable HGLOBAL clipboard formats (text, DIB/DIBV5 screenshots, HDROP files, HTML,
    RTF, PNG, custom registered formats) so copy()/paste() never wipes non-text user clipboard content."""
    if _clip_get is not _CLIP_GET_ORIG or _clip_set is not _CLIP_SET_ORIG:
        return ("__text__", _clip_get())
    if not _open_clip():
        return None
    saved, total = [], 0
    try:
        fmt = _mu.EnumClipboardFormats(0)
        while fmt:
            copyable = fmt in _CLIP_STANDARD_HGLOBAL or (
                0xC000 <= fmt <= 0xFFFF and _clip_format_name(fmt) not in _CLIP_SKIP_NAMES
            )
            if copyable:
                h = _mu.GetClipboardData(fmt)
                if h:
                    sz = _mk.GlobalSize(h)
                    if 0 < sz <= _CLIP_MAX_FORMAT_BYTES and total + sz <= _CLIP_MAX_TOTAL_BYTES:
                        p = _mk.GlobalLock(h)
                        if p:
                            try:
                                saved.append((fmt, ctypes.string_at(p, sz)))
                                total += sz
                            finally:
                                _mk.GlobalUnlock(h)
            fmt = _mu.EnumClipboardFormats(fmt)
        return saved
    finally:
        _mu.CloseClipboard()


def _clip_restore(snap):
    """Restore a snapshot returned by _clip_save() atomically inside one OpenClipboard transaction."""
    if snap is None:
        return
    if isinstance(snap, tuple) and len(snap) == 2 and snap[0] == "__text__":
        if snap[1] is not None:
            _clip_set(snap[1])
        return
    if not _open_clip():
        return
    try:
        _mu.EmptyClipboard()
        for fmt, raw in snap:
            _clip_put_bytes(fmt, raw)
    finally:
        _mu.CloseClipboard()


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


def _virtual_bounds():
    """Virtual desktop bounding box -> (left, top, right, bottom)."""
    g = getattr(_u32, "GetSystemMetrics", None)
    if not g:
        return 0, 0, 1920, 1080
    try:
        vx, vy, vw, vh = int(g(76)), int(g(77)), int(g(78)), int(g(79))
        if vw > 0 and vh > 0:
            return vx, vy, vx + vw, vy + vh
    except Exception:
        pass
    return 0, 0, 1920, 1080


def _virtual_edge():
    """Rightmost 1px column of the virtual desktop -> (x, y, monitor_height). Placing a Chromium ghost window
    here at HWND_BOTTOM keeps 99.95% off-screen while intersecting the monitor by 1px so
    NativeWindowOcclusionTrackerWin never freezes Blink compositing or UIA tree updates."""
    _, vy, vx1, vy1 = _virtual_bounds()
    return vx1 - 1, vy, vy1 - vy


def _frame_rect(h, r):
    """DWM visible frame bounds (excludes invisible 8px resize shadows on Win10/11); falls back to GetWindowRect."""
    try:
        fn = getattr(_dwm, "DwmGetWindowAttribute", None)
        if fn and fn(h, 9, ctypes.byref(r), ctypes.sizeof(r)) == 0 and r.right > r.left and r.bottom > r.top:
            return True
    except Exception:
        pass
    return bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r)))


def _rect_covered(box, target_hwnd=0, stop_after=0):
    """True when opaque, non-layered, non-cloaked visible top-level windows completely cover `box`
    (single window or vertical union of stacked windows along a strip).
    target_hwnd > 0: check only windows strictly above target_hwnd in Z-order (current position).
    target_hwnd < 0: check all windows except -target_hwnd (predicts occlusion once parked at HWND_BOTTOM).
    target_hwnd == 0: check all windows.
    stop_after > 0: check windows up to and including stop_after (predicts occlusion slotted right behind stop_after)."""
    bx0, by0, bx1, by1 = box
    if bx1 <= bx0 or by1 <= by0:
        return True
    try:
        hwnds = _top_hwnds()
    except Exception:
        return False
    r = ctypes.wintypes.RECT()
    cloaked = ctypes.c_int(0)
    dwm_get = getattr(_dwm, "DwmGetWindowAttribute", None)
    skip = -target_hwnd if target_hwnd < 0 else 0
    intervals = []
    for x in hwnds:
        if target_hwnd > 0 and x == target_hwnd:
            break
        if skip and x == skip:
            if stop_after and x == stop_after:
                break
            continue
        if getattr(_u32, "IsIconic", lambda _: 0)(x):
            if stop_after and x == stop_after:
                break
            continue
        if _class_name(x) in SHELL_CLASSES:
            if stop_after and x == stop_after:
                break
            continue
        if getattr(_u32, "GetWindowLongW", lambda *a: 0)(x, -20) & 0x80000:  # WS_EX_LAYERED never occludes in Chromium
            if stop_after and x == stop_after:
                break
            continue
        if dwm_get:
            try:
                cloaked.value = 0
                if dwm_get(x, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value:
                    if stop_after and x == stop_after:
                        break
                    continue
            except Exception:
                pass
        if _u32.GetWindowRect(x, ctypes.byref(r)) and r.left <= bx0 and r.right >= bx1 and r.bottom > by0 and r.top < by1:
            if r.top <= by0 and r.bottom >= by1:
                return True
            intervals.append((max(by0, r.top), min(by1, r.bottom)))
        if stop_after and x == stop_after:
            break
    if not intervals:
        return False
    intervals.sort()
    cov = by0
    for s, e in intervals:
        if s > cov:
            return False
        if e > cov:
            cov = e
            if cov >= by1:
                return True
    return cov >= by1


def _is_occluded(h, ghost=False):
    """True when a non-foreground window's visible monitor area is completely covered by opaque windows above it."""
    if not h or h == getattr(_u32, "GetForegroundWindow", lambda: 0)():
        return False
    r = ctypes.wintypes.RECT()
    ok = bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r))) if ghost else _frame_rect(h, r)
    if not ok:
        return False
    vx0, vy0, vx1, vy1 = _virtual_bounds()
    ix0, iy0, ix1, iy1 = max(r.left, vx0), max(r.top, vy0), min(r.right, vx1), min(r.bottom, vy1)
    if ix1 <= ix0 or iy1 <= iy0:
        return True
    return _rect_covered((ix0, iy0, ix1, iy1), target_hwnd=h)


def _ghost_candidates(w, h_px):
    """Candidate 1px virtual-desktop edge positions -> [(px, py, 1px_strip), ...]."""
    gx, gy, _ = _virtual_edge()
    vx0, vy0, vx1, vy1 = _virtual_bounds()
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
        if not _rect_covered(strip, target_hwnd=th):
            return px, py
    return candidates[0][0], candidates[0][1]


def _pick_ghost_slot(w, h_px, h=0):
    """Pick (gx, gy, z_after, uncovered) for parking a Chromium ghost.
    Prefers an uncovered 1px edge at HWND_BOTTOM (z_after=1). If every monitor edge is covered below fg
    (e.g. single-monitor desktop with a full-screen background host like TextInputHost behind maximized fg),
    slots right behind fg (z_after=fg) at an edge whose 1px strip is uncovered by fg — keeping 0 visible DWM
    frame pixels on screen (8px invisible resize border sits off-screen) while Chromium stays VISIBLE."""
    vx0, _, _, _ = _virtual_bounds()
    gx, gy = _ghost_edge(w, h_px, skip_hwnd=h)
    edge_x = vx0 if gx < vx0 else gx
    th = -h if h else 0
    if not _rect_covered((edge_x, gy, edge_x + 1, gy + h_px), target_hwnd=th):
        return gx, gy, 1, True
    fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
    if fg and fg != h and _user_window(fg):
        for px, py, strip in _ghost_candidates(w, h_px):
            try:
                cov = _rect_covered(strip, target_hwnd=th, stop_after=fg)
            except TypeError:
                cov = _rect_covered(strip, target_hwnd=th)
            if not cov:
                return px, py, fg, True
    return gx, gy, 1, False


def _is_parked_rect(r, h=0):
    """True when a window sits at a winhands Ghost Mode parking coordinate (Win32 -16000 or Chromium 1px edge)."""
    if r.left <= -30000:  # Windows IsIconic minimized sentinel (-32000), not a ghost
        return False
    if r.left <= -15000:
        return True
    gx, _, _ = _virtual_edge()
    vx0, _, _, _ = _virtual_bounds()
    if r.left >= gx - 2:
        return True
    if r.left < vx0 and r.right > r.left and r.right <= vx0 + 2:
        return True
    return False


def _owned_offscreen(owner):
    """Top-level windows owned by `owner` that sit parked off-screen."""
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(h, _):
        r = ctypes.wintypes.RECT()
        if h != owner and _u32.GetAncestor(h, 3) == owner and _u32.GetWindowRect(h, ctypes.byref(r)) and _is_parked_rect(r, h):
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
            if not _u32.IsWindow(h) or not _u32.GetWindowRect(h, ctypes.byref(r)) or not _is_parked_rect(r, h):
                continue
            if WindowLocks().other_active(h):
                continue  # another live winhands session took over this window: do not minimize under it
            P = ctypes.wintypes.POINT
            was_vis = v[1] in (1, 3)
            wp = _WP(ctypes.sizeof(_WP), v[0], 4 if was_vis else 7, P(v[2], v[3]), P(v[4], v[5]), ctypes.wintypes.RECT(*v[6:10]))
            for dlg in _owned_offscreen(h):  # its dialogs were parked too: on screen again when it is restored
                _u32.SetWindowPos(dlg, 0, v[6] + 60, v[7] + 60, 0, 0, 0x0015)  # NOSIZE|NOZORDER|NOACTIVATE
            for dlg in _owned(h):
                _restore_alpha(dlg)
            if not was_vis:
                _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE: back to the taskbar, never steals focus
            _u32.SetWindowPlacement(h, ctypes.byref(wp))
            if was_vis:
                fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                after = fg if (fg and fg != h) else 1
                if (v[0] & 2) or v[1] == 3:
                    style = getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                    getattr(_u32, "SetWindowLongW", lambda *a: 0)(h, -16, style | 0x01000000)
                _slot_behind(h, after, 0, 0, 0, 0, 0x0013 | (0x0020 if ((v[0] & 2) or v[1] == 3) else 0))
            try:
                _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)   # animations back on
                _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)  # uncloak if cloaked
            except Exception:
                pass
            n += 1
        f.unlink(missing_ok=True)
    return n


# ---------- cross-process multi-agent window coordination ----------

LOCK_TIMEOUT = float(os.environ.get("WINHANDS_LOCK_TIMEOUT", "15"))
CLAIM_TTL = float(os.environ.get("WINHANDS_CLAIM_TTL", "35"))


def _cleanup_locks(ref):
    wl = ref()
    if wl is not None:
        try:
            wl.release_all()
        except Exception:
            pass


class WindowLocks:
    """Cross-process per-hwnd coordination for concurrent winhands MCP sessions (Claude/Antigravity/Velox).
    Layer 1: Windows named kernel mutex (`Local\\winhands-hwnd-<h>`) serializes every run/observe step on the
    same window and auto-recovers immediately if a holder crashes (`WAIT_ABANDONED`).
    Layer 2: Lightweight lease JSON in `%LOCALAPPDATA%\\winhands\\locks\\` publishes live ownership (`busy`/`idle`)
    so windows() flags active peers, observe() warns on overlap, and release_ghosts() never minimizes a window
    another live winhands session is actively driving."""

    def __init__(self, lock_dir=None, prefix="Local\\winhands", timeout=None, claim_ttl=None):
        self._dir = pathlib.Path(lock_dir) if lock_dir is not None else None
        self._prefix = prefix
        self._timeout = LOCK_TIMEOUT if timeout is None else float(timeout)
        self._claim_ttl = CLAIM_TTL if claim_ttl is None else float(claim_ttl)
        self._held = {}       # hwnd -> (mutex_handle, owner_tid)
        self._claimed = set() # hwnds whose lease file this process wrote
        self._notices = {}    # hwnd -> one-shot coordination note surfaced in observe()
        self._rlock = threading.RLock()
        self._atexit_done = False

    def _ensure_atexit(self):
        if not self._atexit_done:
            self._atexit_done = True
            atexit.register(_cleanup_locks, weakref.ref(self))

    def _lock_dir(self):
        return self._dir if self._dir is not None else (_GHOST_DIR / "locks")

    def _file(self, h):
        return self._lock_dir() / f"hwnd-{int(h)}.json"

    def read_claim(self, h, ignore_self=True):
        """Active lease metadata for hwnd, or None if free / expired / owner PID is dead (pruned automatically)."""
        if not h:
            return None
        f = self._file(h)
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            pid = int(data.get("pid", 0))
            ts = float(data.get("ts", 0.0))
        except (TypeError, ValueError):
            return None
        if ignore_self and pid == os.getpid():
            return None
        if not pid or not _alive_pid(pid):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        age = max(0.0, time.time() - ts)
        st = data.get("state", "idle")
        if st != "busy" and age > self._claim_ttl:
            if age > self._claim_ttl * 4:
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
            return None
        return {"pid": pid, "hwnd": int(h), "state": st, "ts": ts, "age": age, "title": str(data.get("title") or "")}

    def _write_claim(self, h, state, title=""):
        try:
            d = self._lock_dir()
            d.mkdir(parents=True, exist_ok=True)
            dst = self._file(h)
            tmp = d / f"hwnd-{int(h)}.{os.getpid()}.tmp"
            payload = {"pid": os.getpid(), "hwnd": int(h), "state": state, "ts": time.time(),
                       "title": _clip(title or _title(h), 80)}
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, dst)
        except OSError:
            pass

    def _remove_claim(self, h):
        f = self._file(h)
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if int(data.get("pid", 0)) == os.getpid():
                f.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass

    def acquire(self, h, stop=None, timeout=None):
        """Acquire exclusive cross-process execution lock for hwnd (re-entrant on the same thread)."""
        h = int(h or 0)
        if h <= 0:
            return None
        tid = threading.get_ident()
        with self._rlock:
            held = self._held.get(h)
            if held and held[1] == tid:
                return None
        prev = self.read_claim(h, ignore_self=True)
        hm = _mk.CreateMutexW(None, False, f"{self._prefix}-hwnd-{h}")
        if not hm:
            return None
        wait_s = self._timeout if timeout is None else float(timeout)
        t0 = time.monotonic()
        deadline = t0 + max(0.0, wait_s)
        acquired = False
        abandoned = False
        try:
            while True:
                if stop:
                    stop()
                rem_ms = max(0, min(50, int((deadline - time.monotonic()) * 1000)))
                rc = _mk.WaitForSingleObject(hm, rem_ms)
                if rc == 0:
                    acquired = True
                    break
                if rc == 0x00000080:  # WAIT_ABANDONED: previous holder crashed
                    acquired = True
                    abandoned = True
                    break
                if time.monotonic() >= deadline:
                    break
        except BaseException:
            _mk.CloseHandle(hm)
            raise
        if not acquired:
            _mk.CloseHandle(hm)
            holder = self.read_claim(h, ignore_self=True) or prev
            who = f"pid={holder['pid']}" if holder else "another winhands session"
            title = _clip((holder.get("title") if holder else "") or _title(h), 60)
            label = f" ({title!r})" if title else ""
            raise WindowBusy(f"window hwnd={h}{label} is busy ({who} held the lock for {wait_s:.1f}s); "
                             "retry or target a separate window/tab")
        with self._rlock:
            self._ensure_atexit()
            self._held[h] = (hm, tid)
            self._claimed.add(h)
        self._write_claim(h, "busy")
        waited = time.monotonic() - t0
        msg = None
        if abandoned:
            msg = f"recovered abandoned lock on hwnd={h} (previous winhands session exited unexpectedly)"
        elif waited >= 0.05:
            who = f"pid={prev['pid']}" if prev else "another winhands session"
            msg = f"waited {waited:.1f}s for {who} to finish on hwnd={h}"
        elif prev:
            msg = (f"window hwnd={h} was used {prev['age']:.1f}s ago by another winhands session (pid={prev['pid']}) "
                   "— actions are serialized; detach or open a separate window to work in parallel")
        if msg:
            self._notices[h] = msg
        return msg

    def release_run(self, clear_claims=False):
        """Release all execution mutexes held by the current thread; downgrade leases to idle or delete on done()."""
        tid = threading.get_ident()
        with self._rlock:
            mine = [(h, hm) for h, (hm, otid) in list(self._held.items()) if otid == tid]
            for h, hm in mine:
                self._held.pop(h, None)
                if clear_claims:
                    self._remove_claim(h)
                    self._claimed.discard(h)
                else:
                    self._write_claim(h, "idle")
                _mk.ReleaseMutex(hm)
                _mk.CloseHandle(hm)
            if clear_claims:
                for h in list(self._claimed):
                    if h not in self._held:
                        self._remove_claim(h)
                        self._claimed.discard(h)
                self._notices.clear()

    def release_all(self):
        self.release_run(clear_claims=True)
        with self._rlock:
            for h in list(self._claimed):
                self._remove_claim(h)
            self._claimed.clear()
            self._notices.clear()

    def pop_notice(self, h):
        return self._notices.pop(int(h), None)

    def other_active(self, h):
        return self.read_claim(h, ignore_self=True)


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
                             "ForegroundStaging", "TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow"}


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
        self._min_proc = _WINEVENTPROC(self._min_event)
        self.hk_vk, self._busy, self.block_f22 = 0, False, True
        self.prev, self.target = 0, 0
        self._last_cursor = None
        self._cursor_moved = 0.0
        self._lbtn_t = 0.0
        self.on_summon = None    # on_summon(hwnd): the user picked a parked window (server unparks it)
        self.on_minimize = None  # on_minimize(hwnd): the user minimized a driven window (server ghosts it)
        self.on_reveal = None    # on_reveal(hwnd): the user minimized/closed their covering window (reveal shielded ghosts)

    def _target_hwnd(self):
        d = self.desk() if callable(self.desk) else self.desk
        w = getattr(d, "win", None)
        try:
            return int(w.NativeWindowHandle) if w is not None else 0
        except Exception:
            return 0

    def arm(self, fg=None):
        """A run or observe starts: refresh what winhands drives and which window is the user's. A driven window
        found in front is never taken for the user's: it grabbed the screen after the last step, so the user's
        window gets it back now. While armed the guard also polls the foreground every 15 ms: restoring a
        Chromium window can activate it without any foreground WinEvent."""
        if time.monotonic() > self.until:
            self.hwnds = set()  # a new task: forget the windows of the last one
        self.target = self._target_hwnd()
        self.hwnds |= self._driven()
        fg = _u32.GetForegroundWindow() if fg is None else fg
        root = (_u32.GetAncestor(fg, 3) or fg) if fg else 0
        self.until = float("inf")
        pt = _W.POINT()
        if getattr(_u32, "GetCursorPos", lambda *a: 0)(ctypes.byref(pt)):
            self._last_cursor = (pt.x, pt.y)
        if root and root in self.hwnds:
            if self.user and _u32.IsWindow(self.user):
                self._give_back(fg)
        else:
            self.user = fg if _user_window(fg) else 0
        _fast_gil(True)
        if (self.user or self.target) and not (self.thread and self.thread.is_alive()):
            self.ready.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-focus")
            self.thread.start()
            self.ready.wait(1)
        elif self.tid:
            _mu.PostThreadMessageW(self.tid, 0x0400, 0, 0)  # WM_USER: wake the loop so it starts polling

    def disarm(self, grace=30.0):
        """A run ended: keep watching while the agent thinks between steps (Chromium activates itself seconds
        after the input that woke it). done() ends the task: then only a short tail."""
        self.target = self._target_hwnd()
        self.hwnds |= self._driven()
        self.until = time.monotonic() + grace
        _fast_gil(False)

    def _event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if DEBUG_FOCUS:
            self.trace.append((round(time.monotonic(), 3), hwnd, f"event busy={self._busy} user={self.user} "
                               f"until={round(self.until - time.monotonic(), 1)} driven={sorted(self.hwnds)}"))
        if self._busy:  # reclaiming pumps messages: a nested foreground event is the one we caused
            return
        if self.user:
            fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
            if fg and (fg == self.user or _u32.GetAncestor(fg, 3) == self.user):
                # Synthetic NotifyWinEvent(EVENT_SYSTEM_FOREGROUND) (e.g. Chromium reacting to WM_ACTIVATE):
                # real foreground never left the user's window.
                return
        self._busy = True
        try:
            self.check(hwnd)
        except Exception:
            pass
        finally:
            self._busy = False

    def _live_hwnds(self):
        """Driven hwnds including windows targeted/parked/detached mid-run (plain ints/sets only: safe from hook thread)."""
        d = self.desk() if callable(self.desk) else self.desk
        if not d:
            return self.hwnds
        live = set(getattr(d, "ghosts", ()) or ()) | set(getattr(d, "detached", ()) or ())
        wh = getattr(d, "_win_hwnd", 0) or 0
        if wh:
            live.add(wh)
        live |= set(getattr(d, "_driven_hwnds", ()) or ())
        return (self.hwnds | live) - ({self.user} if self.user else set())

    def _min_event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        """User minimized a window winhands is actively driving -> auto-park in Ghost Mode;
        user minimized their own covering front window -> reveal occlusion-shielded windows behind it."""
        if not hwnd or id_object != 0 or id_child != 0 or time.monotonic() > self.until:
            return
        d = self.desk() if callable(self.desk) else self.desk
        if d and getattr(d, "_is_internal_min", lambda _: False)(hwnd):
            return
        if self.on_minimize and (hwnd in self._live_hwnds() or hwnd == self.target):
            self.hwnds.add(hwnd)
            if self.user == hwnd:
                fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                self.user = fg if (fg and fg != hwnd and _user_window(fg)) else 0
            self.trace.append((round(time.monotonic(), 3), hwnd, "user minimized driven window -> ghost"))
            try:
                self.on_minimize(hwnd)
            except Exception:
                pass
            return
        if self.on_reveal and hwnd == self.user:
            self.trace.append((round(time.monotonic(), 3), hwnd, "user minimized covering window -> reveal"))
            try:
                self.on_reveal(hwnd)
            except Exception:
                pass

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
        fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
        fg_root = (_u32.GetAncestor(fg, 3) or fg) if fg else 0
        try:  # include parked, minimized, or behind-the-user background targets (never the user's foreground window)
            if w is not None:
                h = w.NativeWindowHandle
                if h in hs or getattr(_u32, "IsIconic", lambda _: 0)(h) or (fg_root and h != fg_root):
                    hs.append(h)
        except Exception:
            pass
        return {h for h in hs if h}

    def _picked(self, prev):
        """The window came up from the taskbar or the task switcher: the one in front just before was one of
        them, or the user actively moved/clicked the mouse on one (never merely resting the cursor over the
        taskbar while typing in another app)."""
        if prev and _class_name(_u32.GetAncestor(prev, 2) or prev) in SWITCHERS:
            return True
        pt = _W.POINT()
        if not _u32.GetCursorPos(ctypes.byref(pt)):
            return False
        under = _u32.WindowFromPoint(pt)
        if not (under and _class_name(_u32.GetAncestor(under, 2) or under) in SWITCHERS):
            return False
        cur = (pt.x, pt.y)
        now = time.monotonic()
        if self._last_cursor is None:
            return True  # polling loop never ran (e.g. unit test / first event): trust switcher hit
        if cur != self._last_cursor:
            self._last_cursor = cur
            self._cursor_moved = now
            return True
        gaks = getattr(_u32, "GetAsyncKeyState", None)
        if gaks:
            try:
                if gaks(0x01) & 0x8001:  # VK_LBUTTON currently down or pressed since last check
                    self._lbtn_t = now
                    return True
            except Exception:
                pass
        return (now - self._cursor_moved < 1.5) or (now - self._lbtn_t < 1.5)

    def check(self, h):
        prev, self.prev = self.prev, h
        u = self.user
        if not h or h == u or inputs.consent or time.monotonic() > self.until:
            return
        root = _u32.GetAncestor(h, 3) or h  # GA_ROOTOWNER: a dialog of the user's own window is theirs
        if not u:
            # User just minimized a driven window they were watching: adopt whatever window Windows focused next.
            if root not in self._live_hwnds() and _user_window(h):
                self.user = h
                self.trace.append((round(time.monotonic(), 3), h, "user"))
            return
        if root == u:
            return
        if not _u32.IsWindow(u) or getattr(_u32, "IsIconic", lambda _: 0)(u):
            # User closed or minimized their foreground window (e.g. minimized a game to watch Brave behind it)
            self.hwnds.discard(root)
            self.user = h if _user_window(h) else 0
            if self.on_reveal:
                try:
                    self.on_reveal(u)
                except Exception:
                    pass
            return
        idle = inputs.user_idle() >= 0.6
        hwnds = self._live_hwnds()
        # A window winhands drives is never the user's while it works (it sits off-screen or minimized): Chromium
        # activates itself now and then on background input, even under Windows' focus lock. Another window of
        # a driven app (its popup, a newly detached browser window) counts too while idle or mid-run unless it is
        # another pre-existing top-level window the user clicked (e.g. a second Brave window watching a video).
        d = self.desk() if callable(self.desk) else self.desk
        preexisting_user = not idle and _user_window(root) and root in (getattr(d, "before", None) or ())
        same_pid = _pid_of(root) in {_pid_of(x) for x in hwnds}
        mine = root in hwnds or (same_pid and not preexisting_user and (idle or (self.until == float("inf") and not self._picked(prev))))
        live_ghosts = (set(getattr(d, "ghosts", ()) or ()) | set(getattr(d, "detached", ()) or ())) if d else set()
        is_dlg = h != root or _class_name(h) == "#32770"
        if mine and root in hwnds and not idle and not is_dlg and (
            self._picked(prev) or (self.until != float("inf") and root not in live_ghosts)
        ):
            # the user clicked a parked window's taskbar button / Alt+Tab, or actively brought up a window
            # after done() already released it from Ghost Mode: hand it over immediately and never fight them.
            self.hwnds.discard(root)
            self.user = root
            self.trace.append((round(time.monotonic(), 3), h, "user picked a parked window"))
            if self.on_summon:
                self.on_summon(root)
            return
        if not mine and (not idle or self.until != float("inf")):
            # the user switched windows, or between steps an app of theirs came up by itself (a game that
            # finished loading): follow, never fight
            if prev:
                inputs.fake_active.discard(_u32.GetAncestor(prev, 2) or prev)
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
        if ok and h and h != u and _u32.IsWindow(h) and not getattr(_u32, "IsIconic", lambda _: 0)(h):
            # Also slot the jumped window or its modal file-picker dialog (#32770) behind the user's window
            _slot_behind(h, u, 0, 0, 0, 0, 0x0013)  # NOSIZE|NOMOVE|NOACTIVATE (never promotes to WS_EX_TOPMOST)
        if ok and h:
            inputs.fake_active.discard(_u32.GetAncestor(h, 2) or h)
        ms = round((time.monotonic() - now) * 1000)
        self.trace.append((round(now, 3), h, f"given back in {ms} ms" if ok else f"give back FAILED ({ms} ms)"))

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        hook = _mu.SetWinEventHook(0x0003, 0x0003, None, self._proc, 0, 0, 0x0000)  # FOREGROUND; OUTOFCONTEXT: our own calls count too
        min_hook = _mu.SetWinEventHook(0x0016, 0x0016, None, self._min_proc, 0, 0, 0x0000)  # EVENT_SYSTEM_MINIMIZESTART
        for vk in (0x87, 0x86, 0x84, 0x83, 0x82, 0x81, 0x80):  # F24, F23, F21..F17 (skip F22): supports multiple sessions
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
                armed = (bool(self.user) or bool(self._live_hwnds())) and time.monotonic() <= self.until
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
                    pt = _W.POINT()
                    if _u32.GetCursorPos(ctypes.byref(pt)):
                        cur = (pt.x, pt.y)
                        if self._last_cursor is not None and cur != self._last_cursor:
                            self._cursor_moved = time.monotonic()
                        self._last_cursor = cur
                    if getattr(_u32, "GetAsyncKeyState", lambda _: 0)(0x01) & 0x8000:
                        self._lbtn_t = time.monotonic()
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
            if min_hook:
                _mu.UnhookWinEvent(min_hook)
            if self.hk_vk:
                _u32.UnregisterHotKey(None, 0x5A00 + self.hk_vk)
            if blocking:
                _u32.UnregisterHotKey(None, 0x5B85)
            if shell_win:
                _mu.DeregisterShellHookWindow(shell_win)
                _mu.DestroyWindow(shell_win)

    def _unflash(self, h):
        """Stop the taskbar flash of a window winhands drives (a refused self-activation), while the guard works."""
        if not h or time.monotonic() > self.until or (_u32.GetAncestor(h, 3) or h) not in self._live_hwnds():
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
        self.locks = WindowLocks() # cross-process per-hwnd execution mutex + soft session lease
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
        self._dialog_owners = {}       # modal dialog hwnd -> owner hwnd (restored when dialog closes)
        self._driven_hwnds = set()     # plain ints of background windows targeted during this task (hook-thread safe)
        self.parker = DialogParker(self._park_dialog, self._fade_new)
        self.last_ghost_use = 0.0
        self.stop = lambda: None
        self.ct = dict(auto.ControlTypeNames)
        ia = _AutomationClient.instance().IUIAutomation
        cr, cr_g = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        cr_s, cr_gs = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        for pid in (P_RID, P_RECT, P_PID, P_TYPE, P_NAME, P_FOCUS, P_ENABLED, P_CLASS, P_INVOKE,
                    P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TOGGLE_OK, P_VALUE_OK, P_LEGACY_OK, P_VALUE,
                    P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE):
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
                fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                fg_root = (_u32.GetAncestor(fg, 3) or fg) if fg else 0
                if fg_root and h != fg_root:
                    self.__dict__.setdefault("_driven_hwnds", set()).add(h)
                owner = getattr(_u32, "GetAncestor", lambda *a: 0)(h, 3)
                if owner and owner != h and getattr(_u32, "IsWindow", lambda _: 0)(owner):
                    self.__dict__.setdefault("_dialog_owners", {})[h] = owner
            except Exception:
                pass

    @property
    def acted(self):
        return bool(self.__dict__.get("_acted", False))

    @acted.setter
    def acted(self, val):
        self.__dict__["_acted"] = bool(val)
        self.__dict__["_fresh_obs"] = None

    def _glock(self):
        lock = self.__dict__.get("_ghost_lock")
        if lock is None:
            lock = self._ghost_lock = threading.RLock()
        return lock

    def lock_window(self, h, timeout=None):
        """Acquire cross-process execution lock for hwnd when WindowLocks is configured on this Desk."""
        locks = self.__dict__.get("locks")
        if locks is None or not h:
            return None
        return locks.acquire(h, stop=getattr(self, "stop", None), timeout=timeout)

    def unlock_windows(self, clear_claims=False):
        """Release all execution mutexes held by this Desk; clear_claims=True drops soft leases on done()/idle."""
        locks = self.__dict__.get("locks")
        if locks is not None:
            locks.release_run(clear_claims=clear_claims)

    def _other_session(self, h):
        locks = self.__dict__.get("locks")
        return locks.other_active(h) if (locks is not None and h) else None

    # --- ghost mode (minimized windows & 100%-occluded Chromium windows kept active off-screen) ---
    def ensure_ghost(self, h):
        """Park minimized (IsIconic) windows OR 100%-occluded Chromium browser windows at an uncovered 1px
        virtual-desktop edge (HWND_BOTTOM, SW_SHOWNOACTIVATE, DWM transitions disabled) so Chromium never enters
        NativeWindowOcclusionTrackerWin's OCCLUDED/HIDDEN state (which blocks file pickers, freezes F5/OAuth
        reloads on blank gray, and stalls React clicks) and DialogParker catches #32770 dialogs off-screen."""
        if not h or not _u32.IsWindow(h):
            return False
        with self._glock():
            self.last_ghost_use = time.monotonic()
            if h in self.ghosts and not _u32.IsIconic(h):
                return True
            iconic = bool(_u32.IsIconic(h))
            occluded_browser = False
            if not iconic:
                if (inputs.virtual and not inputs.consent
                        and _class_name(h) == "Chrome_WidgetWin_1"
                        and _exe(_pid(h)).lower() in BROWSERS
                        and h != getattr(_u32, "GetForegroundWindow", lambda: 0)()
                        and _is_occluded(h, ghost=False)):
                    occluded_browser = True
                else:
                    return False
            is_chrome = _class_name(h).startswith("Chrome_WidgetWin_")
            wp0 = self.ghosts.get(h)
            if not isinstance(wp0, _WP):
                wp0 = _WP(ctypes.sizeof(_WP))
                _u32.GetWindowPlacement(h, ctypes.byref(wp0))
                if occluded_browser:
                    zoomed0 = bool(getattr(_u32, "IsZoomed", lambda _: 0)(h))
                    wp0.showCmd = 3 if zoomed0 else 1
                    if zoomed0:
                        wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
            r0 = ctypes.wintypes.RECT()
            have_r0 = occluded_browser and bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)))
            z_after = 1
            if is_chrome:
                _, _, vh = _virtual_edge()
                vx0, vy0, vx1, vy1 = _virtual_bounds()
                if occluded_browser and have_r0:
                    w = max(800, min(r0.right - r0.left, max(1920, vx1 - vx0)))
                    h_px = max(600, r0.bottom - r0.top)
                else:
                    w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
                    h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top, vh - 40)
                gx, gy, z_after, uncovered = _pick_ghost_slot(w, h_px, h=h)
                if occluded_browser and not uncovered:
                    return False  # every monitor edge is covered (e.g. fullscreen game): leave in place for _pulse_wake
            else:
                w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
                gx, gy = -16000, 0
                h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top)
            if getattr(self, "parker", None):
                self.parker.start()  # before the owner shows/acts: its dialogs fade & park off-screen
            if h not in self.ghosts:
                self.ghosts[h] = wp0
            if occluded_browser:
                self.__dict__.setdefault("_occluded_ghosts", set()).add(h)
                if have_r0:
                    self.__dict__.setdefault("_occluded_rects", {})[h] = (r0.left, r0.top, r0.right, r0.bottom)
            try:
                _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)   # DWMWA_TRANSITIONS_FORCEDISABLED
            except Exception:
                pass
            if occluded_browser:
                wp = _WP(ctypes.sizeof(_WP), 0, 4, wp0.ptMin, wp0.ptMax, ctypes.wintypes.RECT(gx, gy, gx + w, gy + h_px))
                _u32.SetWindowPlacement(h, ctypes.byref(wp))                          # SW_SHOWNOACTIVATE to uncovered edge
                if z_after == 1:
                    _u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010)                  # HWND_BOTTOM | SWP_NOACTIVATE
                else:
                    _slot_behind(h, z_after, gx, gy, w, h_px, 0x0010)                 # behind fg (above full-screen host)
                inputs.fake_active.discard(h)
                time.sleep(0.08)  # let Chromium's NativeWindowOcclusionTrackerWin flip OCCLUDED -> VISIBLE
            else:
                wp = _WP(ctypes.sizeof(_WP), 0, 7, wp0.ptMin, wp0.ptMax, ctypes.wintypes.RECT(gx, gy, gx + w, gy + h_px))
                _u32.SetWindowPlacement(h, ctypes.byref(wp))                          # update rcNorm while SW_SHOWMINNOACTIVE
                _u32.ShowWindow(h, 4)                                                 # SW_SHOWNOACTIVATE to (gx, gy)
                if z_after == 1:
                    _u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010)                  # HWND_BOTTOM | SWP_NOACTIVATE
                else:
                    _slot_behind(h, z_after, gx, gy, w, h_px, 0x0010)
                inputs.fake_active.discard(h)
                time.sleep(0.03)
            return True

    def unghost(self, h, minimize=True, activate=None):
        """Restore a ghost window to its exact original WINDOWPLACEMENT.
        - Originally-minimized ghosts: re-minimized when minimize=True, restored on screen when minimize=False.
        - Occlusion-shielded (originally visible) browsers: put back to their original maximized/normal
          placement behind the foreground window when minimize=True or activate=False (zero focus steal,
          never unexpectedly minimized); activated on screen when minimize=False and activate is not False."""
        with self._glock():
            wp0 = self.ghosts.pop(h, None)
            was_occ = h in self.__dict__.get("_occluded_ghosts", ())
            if was_occ:
                self._occluded_ghosts.discard(h)
            orig_rect = self.__dict__.get("_occluded_rects", {}).pop(h, None)
            self._unpark(h)
            inputs.fake_active.discard(h)
            if not self.ghosts and getattr(self, "parker", None):
                self.parker.stop()
            if wp0 is None or not _u32.IsWindow(h):
                return
            if not isinstance(wp0, _WP):
                return
            if minimize and self._other_session(h):
                return  # another live winhands session is actively using this window: do not restore/minimize under it
            wp = _WP(ctypes.sizeof(_WP), wp0.flags, wp0.showCmd, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
            if was_occ:
                was_zoomed = bool((wp0.flags & 2) or wp0.showCmd == 3)
                passive = minimize or (activate is False)
                if passive:
                    fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                    after = fg if (fg and fg != h) else 1
                    if orig_rect:
                        ox0, oy0, ox1, oy1 = orig_rect
                        rx = ctypes.wintypes.RECT()
                        fg_overlaps = (bool(fg and fg != h)
                                       and getattr(_u32, "GetWindowRect", lambda *a: 0)(fg, ctypes.byref(rx))
                                       and rx.left < ox1 and rx.right > ox0 and rx.top < oy1 and rx.bottom > oy0)
                        if not fg_overlaps:
                            try:
                                h_top = bool(getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -20) & 0x0008)
                                for x in reversed(_top_hwnds()):
                                    if x == h:
                                        continue
                                    ex_x = getattr(_u32, "GetWindowLongW", lambda *a: 0)(x, -20)
                                    if (getattr(_u32, "IsIconic", lambda _: 0)(x) or _class_name(x) in SHELL_CLASSES
                                            or (ex_x & 0x80000) or ((ex_x & 0x0008) and not h_top)):
                                        continue
                                    if (getattr(_u32, "GetWindowRect", lambda *a: 0)(x, ctypes.byref(rx))
                                            and rx.left < ox1 and rx.right > ox0 and rx.top < oy1 and rx.bottom > oy0):
                                        after = x
                                        break
                            except Exception:
                                pass
                    wp.showCmd = 4  # SW_SHOWNOACTIVATE
                    _u32.SetWindowPlacement(h, ctypes.byref(wp))
                    if was_zoomed:
                        style = getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                        getattr(_u32, "SetWindowLongW", lambda *a: 0)(h, -16, style | 0x01000000)  # WS_MAXIMIZE
                        if orig_rect:
                            _slot_behind(h, after, orig_rect[0], orig_rect[1],
                                         orig_rect[2] - orig_rect[0], orig_rect[3] - orig_rect[1], 0x0010 | 0x0020)
                        else:
                            _slot_behind(h, after, 0, 0, 0, 0, 0x0013 | 0x0020)
                    else:
                        _slot_behind(h, after, 0, 0, 0, 0, 0x0013)
                else:
                    wp.showCmd = 3 if was_zoomed else 9  # SW_SHOWMAXIMIZED else SW_RESTORE
                    _u32.SetWindowPlacement(h, ctypes.byref(wp))
            else:
                if minimize:
                    self._mark_internal_min(h)
                    _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE first
                    wp.showCmd = 7         # SW_SHOWMINNOACTIVE: preserves WPF_RESTORETOMAXIMIZED in wp.flags and never steals focus
                else:
                    wp.showCmd = 3 if (wp0.flags & 2) else 9  # SW_SHOWMAXIMIZED if WPF_RESTORETOMAXIMIZED else SW_RESTORE
                _u32.SetWindowPlacement(h, ctypes.byref(wp))
            try:
                _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)
                _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(0)), 4)
            except Exception:
                pass

    def reveal_unoccluded(self, _hwnd=0):
        """Called when the user minimizes/closes their covering front window: restore any occlusion-shielded
        browser whose original screen rect is no longer 100% covered so the user can watch it work live."""
        with self._glock():
            for gh in list(self.__dict__.get("_occluded_ghosts", ())):
                orig = self.__dict__.get("_occluded_rects", {}).get(gh)
                if not orig or not _rect_covered(orig, target_hwnd=gh):
                    self.unghost(gh, minimize=False, activate=False)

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
        if not _u32.GetWindowRect(h, ctypes.byref(r)) or _is_parked_rect(r, h):
            return
        if not _u32.GetWindowRect(owner, ctypes.byref(o)):
            return
        with self._park_lock:
            self.parked.setdefault(h, (owner, r.left, r.top))
        if o.left >= _virtual_edge()[0] - 2:
            try:
                _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(1)), 4)
            except Exception:
                pass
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
                try:
                    _dwm.DwmSetWindowAttribute(d, 13, ctypes.byref(ctypes.c_int(0)), 4)
                except Exception:
                    pass
                _u32.SetWindowPos(d, 0, x, y, 0, 0, 0x0015)

    def check_ghosts(self):
        """Prune closed windows from ghosts."""
        with self._glock():
            for h in list(self.ghosts):
                if not _u32.IsWindow(h):
                    self.ghosts.pop(h, None)
                    self.__dict__.get("_occluded_ghosts", set()).discard(h)
                    self.__dict__.get("_occluded_rects", {}).pop(h, None)

    def release_idle(self, idle):
        """Parked windows stay parked between the steps of a task: re-minimizing and restoring a browser on every
        step made Chromium re-activate itself over the user's window. They go back once the agent has not used
        them for `idle` seconds (done() releases them at once)."""
        with self._glock():
            if self.ghosts and time.monotonic() - self.last_ghost_use > idle:
                self.release_ghosts()
                self.unlock_windows(clear_claims=True)
                return True
            return False

    def release_ghosts(self):
        """Restore all ghosted windows back to their original WINDOWPLACEMENT (minimized or behind foreground)."""
        locks = self.__dict__.get("locks")
        skip = {h for h in list(inputs.fake_active) if self._other_session(h)} if locks is not None else ()
        inputs.release_page_focus(skip=skip, sync=locks is not None)
        self.__dict__.get("_driven_hwnds", set()).clear()
        with self._glock():
            for h in list(self.ghosts):
                self.unghost(h, minimize=True)

    def minimize(self, target=None):
        """Put a window into background Ghost Mode (minimized/invisible to the user, active for winhands)."""
        self.acted = True
        w = self.resolve(target)
        h = w.NativeWindowHandle
        if h in self.__dict__.get("_occluded_ghosts", ()):
            self._occluded_ghosts.discard(h)
            self.__dict__.get("_occluded_rects", {}).pop(h, None)
            wp0 = self.ghosts.get(h)
            if isinstance(wp0, _WP):
                wp0.showCmd = 2
                self.ghosts[h] = wp0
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
                except Exception:
                    pass
                self._mark_internal_min(h)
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

    @staticmethod
    def _win_name(w, h=0):
        try:
            return w.Name or ""
        except Exception:
            return _title(h) if h else ""

    def _guard(self, w):
        nm = self._win_name(w)
        if any(d in nm.lower() for d in self.deny):
            raise PermissionError(f"window {nm!r} is on the denylist")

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
            dead_h = self.__dict__.get("_win_hwnd", 0)
            owner = self.__dict__.get("_dialog_owners", {}).pop(dead_h, 0) if dead_h else 0
            w = self.auto.ControlFromHandle(owner) if (owner and getattr(_u32, "IsWindow", lambda _: 0)(owner)) else None
            if not w:
                fg_ctl = self.auto.GetForegroundControl()
                w = fg_ctl.GetTopLevelControl() if fg_ctl else None
                if not w:
                    fg = _u32.GetForegroundWindow()
                    w = self.auto.ControlFromHandle(fg) if fg else next(iter(self._wins().values()), None)
                    if not w:
                        raise LookupError("no foreground window found; specify target")
        self._guard(w)
        self.lock_window(w.NativeWindowHandle)
        self.ensure_ghost(w.NativeWindowHandle)  # first: a minimized/occluded owner hides its dialogs until parked
        for _ in range(4):  # a modal dialog disables its owner: act on the dialog (pickers can nest a confirm box)
            if _u32.IsWindowEnabled(w.NativeWindowHandle):
                break
            dlg = _dialog_of(w.NativeWindowHandle)
            if not dlg:
                break
            self.__dict__.setdefault("_dialog_owners", {})[dlg] = w.NativeWindowHandle
            if getattr(self, "parker", None) and self.parker.running():
                self._park_dialog(dlg)  # already showing when its owner was parked, or missed by the hook
            w = self.auto.ControlFromHandle(dlg)
        self._guard(w)
        self.lock_window(w.NativeWindowHandle)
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

    def _chat_guard(self, w=None, real=False):
        """Enter in a chat app sends the message: needs run(..., confirm=True) after asking the user.
        In background virtual mode (not real), Enter goes only to the target window `w` — never block it
        just because the user happens to have Discord/WhatsApp/Teams open in the foreground.
        Never block Win32 file/open/save dialogs (#32770) whose title happens to include the site name."""
        if self.confirmed:
            return
        tgt = self._info(w or self.resolve())
        infos = (tgt,) if (inputs.virtual and not real) else (self.foreground_info(), tgt)
        for i in infos:
            if i and _class_name(i["hwnd"]) != "#32770" and is_chat(i["exe"], i["title"]):
                raise GuardBlocked(f"Enter would go to chat app {i['title']!r} ({i['exe']}): "
                                   "ask the user, then run(..., confirm=True)")

    def windows(self):
        """Top-level windows: hwnd, title, exe, bounds, state."""
        self.check_ghosts()
        fg, out = _u32.GetForegroundWindow(), []
        for h, w in self._wins().items():
            try:
                nm = w.Name
                if not nm:
                    continue
                r = w.BoundingRectangle
            except Exception:
                continue
            st = ("background (ghost)" if h in self.__dict__.get("_occluded_ghosts", ())
                  else "min (ghost)" if h in self.ghosts else "min" if _u32.IsIconic(h)
                  else "max" if _u32.IsZoomed(h) else "normal")
            other = self._other_session(h)
            peer = (f' [{"busy" if other["state"] == "busy" else "in use by"} pid={other["pid"]}]' if other else "")
            out.append(f'hwnd={h} "{_clip(nm)}" exe={_exe(_pid(h))} '
                       f'[{r.left},{r.top},{r.right},{r.bottom}] {st}{" foreground" if h == fg else ""}{peer}')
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
        use_g = ghost or w.NativeWindowHandle in self.ghosts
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
        g = h in self.ghosts
        main = self._tree(w, g)
        if self._wake_page(h, main):
            for _ in range(4):
                time.sleep(0.15)
                main = self._tree(w, g)
                if not _needs_wake(main):
                    break
            if _needs_wake(main):
                # Still blank (e.g. OAuth popup / slow SPA still loading over network): allow future wake after cooldown
                self.__dict__.get("woken", {}).pop((h, _title(h)), None)
        else:
            dirty = self.__dict__.get("_occ_dirty")
            if dirty and h in dirty and _class_name(h) == "Chrome_WidgetWin_1" and _is_occluded(h, ghost=g):
                dirty.discard(h)
                self._pulse_wake(h)
                time.sleep(0.18)
                main = self._tree(w, g)
        trees = [main] + [self._tree(p, g) for p in self._popups(w)]
        for t in trees:
            self._annotate_clip(t)
        flat = [n for t in trees for n in flatten(t)]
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
        for ch in node.get("children", ()):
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
        """Prepare a window for PrintWindow / OCR: ghost-parks minimized windows and flushes dirty
        100%-occluded Chromium windows via zero-steal edge peek so screenshots never return stale frames."""
        self.lock_window(h)
        res = self.ensure_ghost(h)
        dirty = self.__dict__.get("_occ_dirty")
        if dirty and h in dirty and _class_name(h) == "Chrome_WidgetWin_1" and _is_occluded(h, ghost=h in self.ghosts):
            dirty.discard(h)
            self._pulse_wake(h)
            time.sleep(0.06)
        return res

    def _pulse_wake(self, h, hold=0.24):
        """Zero-focus-steal visibility pulse behind the covering window to force an occluded Chromium window
        to flush its Blink/OOPIF UIA tree. Prefers a brief uncovered 1px virtual-edge peek via SetWindowPos
        (never minimizes, keeps WS_MAXIMIZE, zero focus steal/rescues); falls back to SW_SHOWMINNOACTIVE /
        SW_SHOWNOACTIVATE only when every monitor edge is covered by fullscreen windows."""
        if h in self.ghosts:
            r0 = ctypes.wintypes.RECT()
            if getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)) and r0.right > r0.left and r0.bottom > r0.top:
                w, hp = max(800, r0.right - r0.left), max(600, r0.bottom - r0.top)
                vx0, _, _, _ = _virtual_bounds()
                gx, gy, z_after, _ = _pick_ghost_slot(w, hp, h=h)
                if (r0.left, r0.top) == (gx, gy):
                    # Already on the best uncovered edge: nudge 1px deeper (DWM visible frame stays 100% off-screen)
                    # and back to force Chromium's occlusion tracker to re-flush without ever touching the user's screen.
                    nx = gx - 1 if gx >= vx0 else gx + 1
                    if z_after == 1:
                        _u32.SetWindowPos(h, 1, nx, gy, w, hp, 0x0010)
                        time.sleep(min(hold, 0.12))
                        _u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
                        _slot_behind(h, z_after, nx, gy, w, hp, 0x0010)
                        time.sleep(min(hold, 0.12))
                        _slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                else:
                    if z_after == 1:
                        _u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
                        _slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                    time.sleep(min(hold, 0.15))
                return
            self.unghost(h, minimize=True)
            self.ensure_ghost(h)
            return
        fg0 = _u32.GetForegroundWindow()
        after = fg0 if (fg0 and fg0 != h) else 1  # fallback behind foreground, else HWND_BOTTOM
        r0 = ctypes.wintypes.RECT()
        have_r0 = bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)))
        try:
            ths = _top_hwnds()
            if h in ths:
                rx = ctypes.wintypes.RECT()
                h_top = bool(getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -20) & 0x0008)
                for x in reversed(ths[:ths.index(h)]):
                    ex_x = getattr(_u32, "GetWindowLongW", lambda *a: 0)(x, -20)
                    if (getattr(_u32, "IsIconic", lambda _: 0)(x) or _class_name(x) in SHELL_CLASSES
                            or (ex_x & 0x80000) or ((ex_x & 0x0008) and not h_top)):
                        continue
                    if not have_r0 or (getattr(_u32, "GetWindowRect", lambda *a: 0)(x, ctypes.byref(rx))
                                       and rx.left < r0.right and rx.right > r0.left
                                       and rx.top < r0.bottom and rx.bottom > r0.top):
                        after = x
                        break
        except Exception:
            pass
        w, hp = (r0.right - r0.left, r0.bottom - r0.top) if have_r0 else (0, 0)
        try:
            _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)   # DWMWA_TRANSITIONS_FORCEDISABLED
        except Exception:
            pass
        try:
            if w > 0 and hp > 0:
                gx, gy, z_after, uncovered = _pick_ghost_slot(w, hp, h=h)
                if uncovered:
                    # Pure SetWindowPos edge peek: keeps WS_MAXIMIZE, never minimizes, 0 focus steals, flushes OOPIF UIA
                    if z_after == 1:
                        _u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)          # HWND_BOTTOM | SWP_NOACTIVATE
                    else:
                        _slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                    time.sleep(hold)
                    _slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010)      # right back behind covering window
                    return
            # Fallback when every monitor edge is 100% fullscreen-covered: focus-preserving min/restore behind `after`
            wp0 = _WP(ctypes.sizeof(_WP))
            _u32.GetWindowPlacement(h, ctypes.byref(wp0))
            zoomed0 = bool(_u32.IsZoomed(h))
            self._mark_internal_min(h)
            _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE
            wp_clean = _WP(ctypes.sizeof(_WP), 0, 7, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
            _u32.SetWindowPlacement(h, ctypes.byref(wp_clean))
            _u32.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
            if zoomed0:
                style = _u32.GetWindowLongW(h, -16)
                _u32.SetWindowLongW(h, -16, style | 0x01000000)
                _slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010 | 0x0020)
            else:
                _slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010)
            inputs.fake_active.discard(h)
        finally:
            try:
                _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(0)), 4)
            except Exception:
                pass

    def _wake_page(self, h, tree):
        """Chromium (Chrome, Edge, Brave, Electron apps) builds a page's tree only while it counts its window as
        visible, and a window parked off-screen or fully covered behind another window counts as occluded: the page
        area comes back as one blank canvas pane. A focus-preserving minimize/restore pulse wakes the renderer's
        AX tree (never activated, zero DWM animation). Resets after actions so reloads / cross-origin SPA
        navigations with the same title still wake; 1.5 s cooldown protects real canvas apps."""
        if _class_name(h) != "Chrome_WidgetWin_1" or h == _u32.GetForegroundWindow():
            return False
        if not _needs_wake(tree):
            return False
        woken = self.__dict__.setdefault("woken", {})
        last_w = self.__dict__.setdefault("_wake_ts", {})
        key = (h, _title(h))
        now = time.monotonic()
        if key in woken or now - last_w.get(h, 0.0) < 1.5:
            return False
        woken[key] = last_w[h] = now
        self.__dict__.get("_occ_dirty", set()).discard(h)
        self._pulse_wake(h, hold=0.30)  # initial wake of blank canvas pane needs ~300ms for heavy SPAs (WhatsApp/Power Apps)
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
        g_tag = (" (background)" if h in self.__dict__.get("_occluded_ghosts", ())
                 else " (minimized/background)" if h in self.ghosts else "")
        head = f'window "{_clip(w.Name or "")}" hwnd={h} exe={exe} [{r[0]},{r[1]},{r[2]},{r[3]}]{g_tag}'
        canvas = self.canvas[h] = canvas_like(flatten(trees[0]), r)
        if mode == "diff" and h in self.last:
            body = diff(self.last[h], lines)
        else:
            trim = exe.lower() in BROWSERS
            body = "\n".join(render(trim_browser_chrome(t) if trim else t, self.reg) if i == 0
                             else "popup:\n" + render(t, self.reg, 1) for i, t in enumerate(trees))
            body = cap_lines(body, SHOW_LINES)
            focused = next((self.reg.id_of(n) for n in flat if n["focused"]), None)
            if focused:
                body += f"\nfocused: {focused}"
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
        return {"text": head + "\n" + body, "canvas": canvas, "hwnd": h, "rect": r, "exe": exe}

    def after_action(self):
        """Validate step: full tree of a new unrelated window, else diff of the target (+popups)."""
        self.check_ghosts()
        try:
            if not self.acted:
                if getattr(self, "done_flag", False):
                    self.release_ghosts()
                    self.done_flag = False
                if self._alive(self.win):
                    h = self.win.NativeWindowHandle
                    g_tag = (" (background)" if h in self.__dict__.get("_occluded_ghosts", ())
                             else " (minimized/background)" if h in self.ghosts else "")
                    return f'window "{_clip(self.win.Name or "")}" hwnd={h}{g_tag} (no UI action)'
                return "(no UI action)"
            fresh = self.__dict__.get("_fresh_obs")
            alive = self._alive(self.win)
            fast = alive and self.canvas.get(self.win.NativeWindowHandle)  # games/canvases
            already = bool(fresh and alive and fresh[0] == self.win.NativeWindowHandle)
            if not already:
                time.sleep(0.03 if fast else 0.05)
            cur_hwnds = [h for h in _top_hwnds() if h not in self.hidden and (_title(h) or _modal(h))]
            new_hwnds = [h for h in cur_hwnds if h not in self.before]
            new = [w for h in new_hwnds if (w := self.auto.ControlFromHandle(h))]
            if new and alive:
                owned = [w for w in new if _u32.GetAncestor(w.NativeWindowHandle, 3) == self.win.NativeWindowHandle
                         and not _modal(w.NativeWindowHandle)]  # menus get diffed; a dialog becomes the target
                if len(owned) < len(new):
                    fg = _u32.GetForegroundWindow()
                    self.win = next((w for w in new if w.NativeWindowHandle == fg), new[-1])
                    return cap_lines(self.observe()["text"])
            elif new:
                self.win = new[-1]
                return cap_lines(self.observe()["text"])
            if not alive:
                dead_h = self.__dict__.get("_win_hwnd", 0)
                owner = self.__dict__.get("_dialog_owners", {}).pop(dead_h, 0) if dead_h else 0
                if owner and getattr(_u32, "IsWindow", lambda _: 0)(owner):
                    ow = self.auto.ControlFromHandle(owner)
                    if ow is not None:
                        self.win = ow
                        return "target window closed\n" + cap_lines(self.observe()["text"])
                self.win = None
                return "target window closed\n" + cap_lines(self.observe()["text"])
            if fast:  # a canvas has no useful tree: skip the ~300 ms UIA diff
                return f'window "{_clip(self.win.Name or "")}" (canvas: tree diff skipped, use show() / ocr())'
            if already:  # observe() already ran after the last UI action in this run: skip duplicate UIA walk
                return f"{fresh[1]} (already observed in run)"
            return self.observe(mode="diff")["text"]
        finally:
            if getattr(self, "done_flag", False):
                self.release_ghosts()
            self.done_flag = False

    # --- element access (fail closed) ---
    def _rec(self, i):
        if isinstance(i, str):
            s = i.strip()
            if s.isdigit() and len(s) >= 2 and int(s) in self.reg.rec:
                i = int(s)
            else:
                raise StaleTarget(f"invalid id {i!r} (expected int; find() returns a string unless raw=True)")
        rec = self.reg.rec.get(i)
        if rec is None:
            raise StaleTarget(f"unknown id {i}; observe first")
        if i not in self.reg.current.get(rec["hwnd"], ()):
            raise StaleTarget(f"id {i} is not in the latest snapshot; observe again")
        return rec

    def _live(self, rec):
        h = rec["hwnd"]
        self.lock_window(h)
        was_ghost = h in self.ghosts
        self.ensure_ghost(h)
        just_ghosted = (not was_ghost) and (h in self.ghosts)
        e = rec["el"]
        try:
            for _ in range(6):
                r = e.CurrentBoundingRectangle
                if r.right > r.left or r.bottom > r.top:
                    break
                time.sleep(0.025)
            wr = ctypes.wintypes.RECT()
            wo = (wr.left, wr.top) if _u32.GetWindowRect(h, ctypes.byref(wr)) else None
            return {"role": role_name(self.ct.get(e.CurrentControlType, "CustomControl")),
                    "name": e.CurrentName or "", "rect": (r.left, r.top, r.right, r.bottom),
                    "win_origin": wo, "just_ghosted": just_ghosted}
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
            hits.sort(key=lambda n: (n["name"].lower() != t, t not in n["name"].lower()))  # exact name, then name match, then value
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
        reg = self.__dict__.get("reg")
        if ids and reg is not None and ids[0] in reg.rec:
            if stale_reason(reg.rec[ids[0]], self._live(reg.rec[ids[0]])):
                ids = self.find(role=role, name=name, raw=True, fresh=True)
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
                except Exception:
                    pass
                break
            time.sleep(0.003)
        if not h_new:
            return False
        self.lock_window(h_new)
        wp0 = _WP(ctypes.sizeof(_WP))
        _u32.GetWindowPlacement(h_new, ctypes.byref(wp0))
        if _u32.IsZoomed(h_new):
            wp0.flags |= 2
        wp0.showCmd = 2
        self.ghosts[h_new] = wp0
        self.detached[h_new] = {"orig": h, "tab": rec["name"]}  # reattach_tabs() moves it back on done()
        self._mark_internal_min(h_new)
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
        self.lock_window(orig)
        self.lock_window(h_new)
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
                    time.sleep(0.12)  # let Chromium finish switching active tab renderer before unlocking orig
                    if _class_name(orig) == "Chrome_WidgetWin_1" and _is_occluded(orig, ghost=orig in self.__dict__.get("ghosts", ())):
                        self._pulse_wake(orig)  # wake HIDDEN->OCCLUDED tab renderer so clicks/focus work
                    break
                if sel < len(tabs) and tabs[sel].get("selected"):
                    break
                time.sleep(0.05)
        return True

    @staticmethod
    def _row_center(rec, live):
        """Click point for an element; for a tree item whose rect spans all children, aim at its header label row
        so clicks track both window relocation and inner tree scrolling without hitting side buttons or nav rails."""
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if rec["role"] == "tree item":
            rr = rec.get("rect")
            ro, lo = rec.get("win_origin"), live.get("win_origin")
            dx = (x0 - rr[0]) if rr else ((lo[0] - ro[0]) if (ro and lo) else 0)
            dy = (y0 - rr[1]) if rr else ((lo[1] - ro[1]) if (ro and lo) else 0)
            lbl = next((ch for ch in rec.get("children", ())
                        if ch["role"] in ("edit", "text") and ch["rect"][3] > ch["rect"][1]), None)
            if lbl:
                cx = max(x0, min(x1, (lbl["rect"][0] + lbl["rect"][2]) // 2 + dx))
                cy = max(y0, min(y1, (lbl["rect"][1] + lbl["rect"][3]) // 2 + dy))
            elif y1 - y0 > 50:
                cy = y0 + 18
        return cx, cy

    def _scroll_if_clipped(self, rec, live, cy, force=False):
        """If an interactive element lies outside its visible viewport (e.g. scrolled off-screen in Ghost Mode
        or clipped in a virtualized tree/list), scroll it into view via UIA ScrollItemPattern (zero focus steal)."""
        role = rec.get("role", "")
        if not force and role not in INTERACTIVE:
            return live
        if not force:
            h = rec["hwnd"]
            x0, _, x1, _ = live["rect"]
            ro, lo = rec.get("win_origin"), live.get("win_origin")
            dx = (lo[0] - ro[0]) if (ro and lo) else 0
            dy = (lo[1] - ro[1]) if (ro and lo) else 0
            clip_y = rec.get("clip_y")
            if clip_y:
                vy0, vy1 = clip_y[0] + dy, clip_y[1] + dy
            else:
                cont = next((n for n in getattr(self, "flat", {}).get(h, ())
                             if n["role"] in ("tree", "list", "table", "document")
                             and n["rect"][0] + dx - 8 <= x0 and n["rect"][2] + dx + 60 >= x1
                             and n["rect"][3] > n["rect"][1]), None)
                if cont is None:
                    return live
                vy0, vy1 = cont["rect"][1] + dy, cont["rect"][3] + dy
            if vy0 + 4 <= cy <= vy1 - 4:
                return live
        try:
            sip = _get_pattern(self._ctl(rec), "GetScrollItemPattern")
            if sip:
                sip.ScrollIntoView()
                time.sleep(0.10)
                live2 = self._live(rec)
                if live2:
                    return live2
        except Exception:
            pass
        return live

    # --- actions (REPL helpers) ---
    def click(self, id=None, name=None, role=None, button="left", double=False, real=False):
        """Act on an element in background via UIA patterns (Win32/WPF) or the agent's own virtual mouse cursor
        (Chromium/web — zero focus steal; real=True forces foreground + physical SendInput)."""
        self.stop()
        self.acted = True
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        if risky(rec["name"]) and rec.get("role") not in NON_RISKY_CLICK_ROLES and not self.confirmed:
            raise GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")
        self._reset_wake(rec["hwnd"])
        x0, y0, x1, y1 = live["rect"]
        cx, cy = self._row_center(rec, live)
        ch_hwnd = inputs._child_target(rec["hwnd"], cx, cy)
        is_chrome = _class_name(ch_hwnd).startswith("Chrome_WidgetWin_")
        if button == "left" and not double and not real and inputs.virtual and is_chrome:
            if rec["role"] == "tab item" and not rec.get("selected") and not _u32.IsIconic(rec["hwnd"]) and rec["hwnd"] not in self.ghosts:
                if self._is_strip_tab(rec["hwnd"], y0) and self.detach_tab(rec, live):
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
                        p = _get_pattern(ctl, "GetInvokePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.Invoke(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("legacy") and not is_chrome and rec["role"] in ("tab item", "hyperlink", "button", "menu item", "split button"):
                    try:
                        p = _get_pattern(ctl, "GetLegacyIAccessiblePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.DoDefaultAction(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("toggle_ok") and rec["role"] in ("check box", "radio button"):
                    try:
                        p = _get_pattern(ctl, "GetTogglePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.Toggle(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("sel_ok") and (rec["role"] in ("radio button", "tree item") or (not is_chrome and rec["role"] in ("tab item", "list item"))):
                    try:
                        p = _get_pattern(ctl, "GetSelectionItemPattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            p.Select(waitTime=0)
                            return
                    except Exception:
                        pass
                if rec.get("expand_ok") and rec["role"] == "button":
                    try:
                        ep = _get_pattern(ctl, "GetExpandCollapsePattern")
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
            raise StaleTarget(f"id {i} {why}; observe again")
        if inputs.virtual and not real:
            live = self._scroll_if_clipped(rec, live, cy)
            cx, cy = self._row_center(rec, live)
            inputs.vclick_at(cx, cy, button, 2 if double else 1, hwnd=rec["hwnd"])
            return
        self._front(self._top_of(rec))
        inputs.click_at(cx, cy, button, 2 if double else 1, real=True)

    def dclick(self, id=None, **kw):
        self.click(id, double=True, **kw)

    def rclick(self, id=None, **kw):
        self.click(id, button="right", **kw)

    @staticmethod
    def _is_strip_tab(hwnd, y0):
        """True when a tab item sits in the browser's top tab strip (<90px from window top), not an in-page ARIA tab."""
        wr = ctypes.wintypes.RECT()
        return bool(_u32.GetWindowRect(hwnd, ctypes.byref(wr)) and y0 - wr.top < 90)

    def _wait_focus(self, rec, timeout=0.45):
        """Poll HasKeyboardFocus after a background click so Ctrl+A/C/V never races occluded Chromium/Monaco."""
        try:
            ctl = self._ctl(rec)
        except Exception:
            time.sleep(0.08)
            return False
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if ctl.HasKeyboardFocus:
                    return True
            except Exception:
                return False
            time.sleep(0.03)
        return False

    def _focus_edit(self, rec, live, h):
        """Focus a Chromium edit/Monaco/Lexical field in background: auto-scrolls clipped edits into view first;
        if an occluded renderer or sticky footer blocks the first click, scrolls via ScrollIntoView + flushes
        visibility via _pulse_wake + re-arms WM_ACTIVATE(WA_ACTIVE) and retries, then settles before chords."""
        x0, y0, x1, y1 = live["rect"]
        live = self._scroll_if_clipped(rec, live, (y0 + y1) // 2)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        inputs.vclick_at(cx, cy, hwnd=h)
        if self._wait_focus(rec):
            time.sleep(0.22)
            return True
        # First click missed (e.g. sticky footer covered the edit or occluded renderer dropped it):
        # scroll into view explicitly and wake if occluded before retrying.
        live = self._scroll_if_clipped(rec, live, cy, force=True)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if _class_name(h) == "Chrome_WidgetWin_1" and _is_occluded(h, ghost=h in self.__dict__.get("ghosts", ())):
            self._pulse_wake(h)
        inputs.fake_active.discard(h)  # re-arm WM_ACTIVATE(WA_ACTIVE) if focus raced tab switch or WA_INACTIVE
        time.sleep(0.06)
        clip_y = rec.get("clip_y")
        ro, lo = rec.get("win_origin"), live.get("win_origin")
        dy = (lo[1] - ro[1]) if (ro and lo) else 0
        near_bottom = bool(clip_y and y1 >= clip_y[1] + dy - 120 and y1 - y0 > 24)
        retry_y = (y0 + 14) if (y1 - y0 <= 8) else (y0 + 10 if near_bottom else cy)
        inputs.vclick_at(cx, retry_y, hwnd=h)
        if self._wait_focus(rec, timeout=0.4):
            time.sleep(0.22)
            return True
        return False

    def copy(self, id=None, name=None, role=None, hwnd=None):
        """Read full text from a code editor, long field, or browser document (where UIA caps ValuePattern at
        500 chars or stores only the URL on document nodes) via background Ctrl+A + Ctrl+C, preserving all
        clipboard formats."""
        self.stop()
        self.acted = True
        h, rec, live = hwnd, None, None
        already = False
        is_doc = False
        if id is not None or name is not None or role is not None:
            rec, live = self._checked(self._id(id, name, role))
            h = rec["hwnd"]
            is_doc = rec.get("role") == "document"
            self._reset_wake(h)
            try:
                already = bool(self._ctl(rec).HasKeyboardFocus)
            except Exception:
                pass
        elif not h:
            h = self.resolve().NativeWindowHandle
        else:
            self.lock_window(h)

        def _focus_target():
            if not rec or not live:
                return
            x0, y0, x1, y1 = live["rect"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            if inputs.virtual:
                if is_doc:
                    # Click the safe top-left viewport gutter so we focus the document & dismiss any Translate/info
                    # popup without triggering centered page links/buttons.
                    px = x0 + 6 if (x1 - x0) > 20 else cx
                    py = y0 + 6 if (y1 - y0) > 20 else cy
                    inputs.vclick_at(px, py, hwnd=h)
                    time.sleep(0.10)
                else:
                    self._focus_edit(rec, live, h)
            else:
                self._front(self._top_of(rec))
                px = (x0 + 6 if (x1 - x0) > 20 else cx) if is_doc else cx
                py = (y0 + 6 if (y1 - y0) > 20 else cy) if is_doc else cy
                inputs.click_at(px, py, real=True)
                time.sleep(0.06)

        if rec is not None and not already:
            _focus_target()
        with _clip_lock(stop=self.stop):
            prev = _clip_save()
            sentinel = f"__WINHANDS_COPY_{time.monotonic_ns()}__"
            min_len = 0 if is_doc else (len((rec.get("value") or "").rstrip("…").strip()) if rec else 0)

            def _grab_once():
                _clip_set_transient(sentinel)
                if inputs.virtual:
                    inputs.vkey("ctrl+a", hwnd=h)
                    time.sleep(0.12)
                    inputs.vkey("ctrl+c", hwnd=h)
                else:
                    inputs.press("ctrl+a")
                    time.sleep(0.05)
                    inputs.press("ctrl+c")
                end = time.monotonic() + 0.55
                while time.monotonic() < end:
                    time.sleep(0.04)
                    got = _clip_get()
                    if got is not None and got != sentinel:
                        return got
                return None

            try:
                got = _grab_once()
                if got is None and rec is not None and already:
                    # Cold focus or browser popup (e.g. Translate bubble) swallowed Ctrl+A/C despite HasKeyboardFocus:
                    # re-arm WA_ACTIVE, explicitly click into the document/field, and retry once.
                    inputs.fake_active.discard(h)
                    _focus_target()
                    got = _grab_once()
                if got is not None and min_len and len(got.strip()) < min_len:
                    # Monaco copies only the current line when Ctrl+A races cold focus; settle once and retry.
                    time.sleep(0.15)
                    got2 = _grab_once()
                    if got2 is not None and len(got2) > len(got):
                        got = got2
                if got is not None:
                    return got
                return "" if is_doc else (rec.get("value", "") if rec else "")
            finally:
                try:
                    _clip_restore(prev)
                except Exception:
                    pass

    def paste(self, text, id=None, name=None, role=None, replace=False, hwnd=None):
        """Paste exact text (ideal for multi-line formulas / Monaco editors) via Ctrl+V in background without
        stealing focus, saving and restoring all clipboard formats."""
        self.stop()
        self.acted = True
        h, rec = hwnd, None
        if id is not None or name is not None or role is not None:
            rec, live = self._checked(self._id(id, name, role))
            h = rec["hwnd"]
            x0, y0, x1, y1 = live["rect"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            if inputs.virtual:
                if _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_"):
                    self._focus_edit(rec, live, h)
                else:
                    inputs.vclick_at(cx, cy, hwnd=h)
                    time.sleep(0.04)
            else:
                self._front(self._top_of(rec))
                inputs.click_at(cx, cy, real=True)
                time.sleep(0.04)
        elif not h:
            h = self.resolve().NativeWindowHandle
        else:
            self.lock_window(h)
        self._reset_wake(h)
        if replace:
            if inputs.virtual:
                inputs.vkey("ctrl+a", hwnd=h)
                time.sleep(0.12 if _class_name(h).startswith("Chrome_WidgetWin_") else 0.02)
                inputs.vkey("backspace", hwnd=h)
                time.sleep(0.03)
            else:
                inputs.press("ctrl+a")
                inputs.press("backspace")
        with _clip_lock(stop=self.stop):
            prev = _clip_save()
            try:
                _clip_set_transient(text)
                if inputs.virtual:
                    inputs.vkey("ctrl+v", hwnd=h)
                else:
                    inputs.press("ctrl+v")
                time.sleep(0.12)
            finally:
                try:
                    _clip_restore(prev)
                except Exception:
                    pass

    @staticmethod
    def _is_address_bar(rec):
        return rec.get("role") == "edit" and any(
            k in (rec.get("name") or "").lower() for k in ("direcciones", "address", "search bar", "url"))

    def set_value(self, id=None, value="", name=None, role=None):
        self.acted = True
        rec, live = self._checked(self._id(id, name, role))
        h = rec["hwnd"]
        self._reset_wake(h)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        is_chrome = _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")
        if not rec.get("settable") and not (is_chrome and rec["role"] in ("edit", "combo box")):
            raise ValueError(f"id {id} is not settable")
        if inputs.virtual and is_chrome:
            self._focus_edit(rec, live, h)  # let Chromium process posted click + move DOM focus before Ctrl+A
            inputs.vkey("ctrl+a", hwnd=h)
            time.sleep(0.12)  # let Blink/Monaco complete SelectAll before paste/backspace
            if not value:
                inputs.vkey("backspace", hwnd=h)
            elif "\n" in value or len(value) > 20 or any(c in value for c in "({[\"'"):
                self.paste(value, hwnd=h)
            else:
                inputs.vkey("backspace", hwnd=h)
                time.sleep(0.03)
                inputs.vtext(value, hwnd=h)
            return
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
        rec, live = self._checked(self._id(id, name, role))
        h = rec["hwnd"]
        self._reset_wake(h)
        c = self._ctl(rec)
        x0, y0, x1, y1 = live["rect"]
        has_rect = x1 > x0 and y1 > y0
        if has_rect:
            cx, cy = self._row_center(rec, live)
            inputs.notify_click(cx, cy)
        if what == "focus":
            if not _in_front(h):
                _may_take_front()  # UIA SetFocus brings the window to the front
            return c.SetFocus()
        is_chrome = inputs.virtual and _class_name(h).startswith("Chrome_WidgetWin_")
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
                if sib:
                    sx0, sy0, sx1, sy1 = sib["rect"]
                    inputs.vclick_at((sx0 + sx1) // 2, (sy0 + sy1) // 2, hwnd=h)
                    return None
                if what == "collapse":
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
                inputs.vclick_at(cx, cy, hwnd=h)
                return None
        get, meth = {"invoke": ("GetInvokePattern", "Invoke"), "toggle": ("GetTogglePattern", "Toggle"),
                     "select": ("GetSelectionItemPattern", "Select"),
                     "expand": ("GetExpandCollapsePattern", "Expand"),
                     "collapse": ("GetExpandCollapsePattern", "Collapse"),
                     "scroll_into_view": ("GetScrollItemPattern", "ScrollIntoView")}[what]
        p = _get_pattern(c, get)
        if not p:
            raise ValueError(f"element does not support {what}")
        m = getattr(p, meth)
        return m() if what == "scroll_into_view" else m(waitTime=0)

    @staticmethod
    def _needs_paste(text):
        """True when Chromium text entry should use atomic Ctrl+V paste instead of WM_CHAR:
        non-BMP chars (emojis would split into unpaired UTF-16 surrogates), newlines, or longer captions
        that Lexical/Draft.js/WhatsApp/Meta Business Suite rich-text editors drop under raw WM_CHAR."""
        return "\n" in text or len(text) > 20 or any(ord(c) > 0xFFFF for c in text)

    def type(self, text, id=None, name=None, role=None, enter=False, real=False):
        """With a target: SetValue if settable (instant, background) else background virtual click + WM_CHAR/paste.
        Without: background virtual keystrokes into the target window (real=True forces foreground + SendInput).
        enter=True in a chat app (CHAT_APPS) needs confirm=True: Enter sends the message."""
        self.acted = True
        w, rec, live = None, None, None
        if id is not None or name is not None or role is not None:
            rec, live = self._checked(self._id(id, name, role))
            w = self._top_of(rec)
        if enter:
            self._chat_guard(w, real=real)  # before anything is typed or set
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
                self._reset_wake(h)
                if is_chrome and self._is_address_bar(rec):
                    # Address bar: replace existing URL cleanly instead of appending onto the middle of it
                    inputs.vclick_at(cx, cy, hwnd=h)
                    time.sleep(0.08)
                    inputs.vkey("ctrl+a", hwnd=h)
                    time.sleep(0.05)
                    self.paste(text, hwnd=h)
                    if enter:
                        time.sleep(0.04)
                        inputs.vkey("enter", hwnd=h)
                    return
                if is_chrome:
                    self._focus_edit(rec, live, h)
                    if self._needs_paste(text):
                        self.paste(text, hwnd=h)
                    else:
                        inputs.vtext(text, hwnd=h)
                else:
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
            if _class_name(h).startswith("Chrome_WidgetWin_") and ("\n" in text or any(ord(c) > 0xFFFF for c in text)):
                self.paste(text, hwnd=h)
            else:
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
            self._chat_guard(real=real)
        if inputs.virtual and not real:
            w = self.resolve()
            self._reset_wake(w.NativeWindowHandle)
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
            all_tabs = [n for n in nodes if n["role"] == "tab item"]
            strip_tabs = [n for n in all_tabs if self._is_strip_tab(h, n["rect"][1])]
            tabs = strip_tabs or all_tabs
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
        h = rec["hwnd"]
        self._reset_wake(h)
        x0, y0, x1, y1 = live["rect"]
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if inputs.virtual and not real:
            is_chrome = _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")
            if is_chrome and h != _u32.GetForegroundWindow():
                # Chromium drops WM_MOUSEWHEEL when WindowFromPoint misses a covered/off-screen window:
                # try UIA ScrollPattern on rec (or its tightest scrollable ancestor), else ScrollIntoView on a
                # child item (virtualized trees/lists), else focus + keyboard scroll.
                scroll_cand = rec if rec.get("scrollable") else next(
                    (n for n in reversed(getattr(self, "flat", {}).get(h, ()))
                     if n.get("scrollable") and n["role"] != "document"
                     and n["rect"][0] <= x0 and n["rect"][1] <= y0 and n["rect"][2] >= x1 and n["rect"][3] >= y1),
                    None)
                if scroll_cand is not None:
                    try:
                        ctl_s = self._ctl(scroll_cand)
                        sp = ctl_s.GetScrollPattern() if hasattr(ctl_s, "GetScrollPattern") else ctl_s.GetPattern(10004)
                        if sp and sp.VerticallyScrollable:
                            amt = 0 if dir == "up" else 3  # LargeDecrement / LargeIncrement (2 = NoAmount)
                            for _ in range(max(1, (abs(n) + 2) // 3)):
                                sp.Scroll(2, amt)
                            return
                    except Exception:
                        pass
                if rec["role"] in ("tree", "list", "table"):
                    ro, lo = rec.get("win_origin"), live.get("win_origin")
                    dy = (lo[1] - ro[1]) if (ro and lo) else 0
                    clip_y = rec.get("clip_y")
                    vy0, vy1 = (clip_y[0] + dy, clip_y[1] + dy) if clip_y else (y0, y1)
                    items = [m for m in getattr(self, "flat", {}).get(h, ())
                             if m["role"] in ("tree item", "list item", "data item")
                             and m["rect"][0] >= x0 - 4 and m["rect"][2] <= x1 + 60]
                    target_item = None
                    if items:
                        if dir == "down":
                            below = [m for m in items if m["rect"][1] >= vy1 - 20]
                            target_item = below[min(max(0, abs(n) - 1), len(below) - 1)] if below else items[-1]
                        else:
                            above = [m for m in items if m["rect"][1] < vy0 + 4 or m["rect"][3] <= vy0 + 20]
                            target_item = above[-min(max(1, abs(n)), len(above))] if above else items[0]
                    if target_item is not None:
                        try:
                            sip = _get_pattern(self._ctl(target_item), "GetScrollItemPattern")
                            if sip:
                                sip.ScrollIntoView()
                                return
                        except Exception:
                            pass
                inputs.vclick_at(cx, cy, hwnd=h)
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

    @staticmethod
    def _find_dialog_edit(dh):
        """Find the file-name Win32 Edit HWND inside a #32770 Common Item Dialog (locale-independent via ID 1148)."""
        item = inputs._u32.GetDlgItem(dh, 1148)  # cmb13 (ComboBoxEx32) or edt1 (Edit)
        if not item:
            return 0
        if _class_name(item) in inputs.EDIT_CLASSES:
            return item
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, _W.HWND, _W.LPARAM)
        def _cb(ch, _):
            if _class_name(ch) in inputs.EDIT_CLASSES:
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
        pre_dlgs = {x for x in _top_hwnds() if _class_name(x) == "#32770"}
        parent_h = 0
        dh = 0
        if id is not None or name is not None or role is not None:
            i = self._id(id, name, role)
            rec = self._rec(i)
            parent_h = rec["hwnd"]
            self.ensure_ghost(parent_h)
            if getattr(self, "parker", None) and parent_h in self.ghosts:
                self.parker.start()
            self.click(i)
            pid = _pid(parent_h)
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                self.stop()
                dh = _dialog_of(parent_h) or 0
                if not dh:
                    for cand in _top_hwnds():
                        if cand not in pre_dlgs and _class_name(cand) == "#32770" and (
                            _u32.GetAncestor(cand, 3) == parent_h or _pid(cand) == pid
                        ):
                            dh = cand
                            break
                if dh:
                    break
                time.sleep(0.1)
        else:
            w = self.resolve()
            h = w.NativeWindowHandle
            if _class_name(h) == "#32770":
                dh = h
                parent_h = _u32.GetAncestor(dh, 3) or self.__dict__.get("_dialog_owners", {}).get(dh, 0)
            else:
                parent_h = h
                end = time.monotonic() + min(timeout, 2.0)
                while time.monotonic() < end:
                    dh = _dialog_of(parent_h) or 0
                    if dh:
                        break
                    time.sleep(0.1)
        if not dh:
            raise TimeoutError(f"file picker dialog did not open within {timeout}s")
        if parent_h and parent_h != dh:
            self.__dict__.setdefault("_dialog_owners", {})[dh] = parent_h
            if getattr(self, "parker", None) and parent_h in self.ghosts:
                self._park_dialog(dh)
        # Wait briefly for Common Item Dialog child controls to finish initializing
        eh = 0
        end_edit = time.monotonic() + 2.0
        while time.monotonic() < end_edit:
            eh = self._find_dialog_edit(dh)
            if eh:
                break
            time.sleep(0.05)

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
            time.sleep(0.08)
            inputs._dialog_default(dh)

        if len(abs_paths) == 1:
            _submit_text(abs_paths[0])
        else:
            _submit_text(os.path.dirname(abs_paths[0]))
            time.sleep(0.5)
            eh = self._find_dialog_edit(dh) or eh
            _submit_text(" ".join(f'"{os.path.basename(p)}"' for p in abs_paths))
        end_close = time.monotonic() + 4.0
        while time.monotonic() < end_close and _u32.IsWindow(dh):
            time.sleep(0.08)
        if _u32.IsWindow(dh):
            raise TimeoutError("file picker dialog did not accept the file(s); check path or file filter")
        if parent_h and _u32.IsWindow(parent_h):
            pw = self.auto.ControlFromHandle(parent_h)
            if pw is not None:
                self.win = pw
            self._reset_wake(parent_h)
        names = ", ".join(os.path.basename(p) for p in abs_paths)
        return f"uploaded {len(abs_paths)} file(s): {names}"

    def wait_for(self, name=None, role=None, timeout=5.0):
        if name is None and role is None:
            raise ValueError("wait_for() requires name and/or role")
        end = time.time() + timeout
        while time.time() < end:
            self.stop()
            ids = self.find(role=role, name=name, raw=True, fresh=True)
            if ids:
                return ids[0]
            time.sleep(0.15)
        what = f"{name!r} (role={role!r})" if role is not None else repr(name)
        raise TimeoutError(f"{what} not found in {timeout}s")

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
        transient = None
        while time.time() < end:
            self.stop()
            time.sleep(0.2)
            new = []
            for h, w in self._wins().items():
                if h in before or not self._usable(w):
                    continue
                nm = self._win_name(w, h)
                if not title or title.lower() in nm.lower():
                    new.append((h, w, nm))
            if new:
                h, w, nm = new[0]
                self._guard(w)
                was_alive = self._alive(w)
                note = ""
                if background:
                    self.minimize(h)
                if keep:
                    note = self._keep_front(fg0, h)
                elif background:
                    pass
                elif not inputs.virtual:
                    try:
                        self._front(w)
                    except Exception as e:  # keep going (the window exists) but say it is not in front
                        note = f" (not brought to front: {e})"
                dead = was_alive and not self._alive(w)
                final_name = None
                if not dead:
                    try:
                        final_name = w.Name or nm
                    except Exception:
                        dead = not self._alive(w)
                        final_name = _title(h) or nm
                if dead:
                    # Transient window (single-instance browser handoff or splash screen): never point self.win
                    # at a dead window or crash with COMError reading w.Name.
                    before.add(h)
                    transient = nm or transient or cmd
                    end = min(end, time.time() + 0.6)
                    continue
                self.win = w
                self.before = set(_top_hwnds()) - self.hidden
                return (final_name or nm) + note
        if transient is not None:
            self.before = set(_top_hwnds()) - self.hidden
            if self._alive(self.win):
                prev = self._win_name(self.win, self.win.NativeWindowHandle)
                return f"{prev or transient} (handed off to existing window)"
            return f"{transient} (transient window closed)"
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
            _slot_behind(h, fg0, 0, 0, 0, 0, 0x0013)  # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE (never promotes to TOPMOST)
        if _u32.GetForegroundWindow() != fg0:
            return f" (it took the screen from the user's {_title(fg0)!r}: could not give it back)"
        return " (opened behind the user's window: work on it in the background)"

    @staticmethod
    def _resolve_app_cmd(cmd):
        """Resolve bare executables registered in Windows App Paths (e.g. brave.exe, chrome.exe, msedge.exe,
        winword.exe) that are not on %PATH%, so WMI Win32_Process.Create launches them on the first try."""
        s = cmd.strip()
        if not s or s.startswith('"'):
            return cmd
        parts = s.split(None, 1)
        exe, rest = parts[0], parts[1] if len(parts) > 1 else ""
        if "\\" in exe or "/" in exe or os.path.exists(exe) or shutil.which(exe):
            return cmd
        cands = [exe] if "." in exe else [exe + ".exe", exe]
        if winreg is not None:
            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for name in cands:
                    try:
                        with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}") as k:
                            val, _ = winreg.QueryValueEx(k, None)
                            if val:
                                val = val.strip().strip('"')
                                if os.path.exists(val):
                                    return f'"{val}"' + (f" {rest}" if rest else "")
                    except OSError:
                        pass
        known = {
            "brave.exe": ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            "chrome.exe": ("Google", "Chrome", "Application", "chrome.exe"),
            "msedge.exe": ("Microsoft", "Edge", "Application", "msedge.exe"),
        }
        rel = known.get(cands[0].lower())
        if rel:
            for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
                if base:
                    p = os.path.join(base, *rel)
                    if os.path.exists(p):
                        return f'"{p}"' + (f" {rest}" if rest else "")
        return cmd

    @staticmethod
    def _spawn(cmd, show=None):
        """Launch outside our process tree: MCP clients put the server in a kill-on-close job, so
        a plain child app would die (unsaved work included) when the session ends. Never inherit
        our stdio either: under MCP stdio it would corrupt/hold the protocol pipe.
        show: nCmdShow for the app's first window (4 SW_SHOWNOACTIVATE, 7 SW_SHOWMINNOACTIVE); apps may ignore it."""
        cmd = Desk._resolve_app_cmd(cmd)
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

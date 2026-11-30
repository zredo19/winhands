"""UI Automation: Codex-style window trees (pure formatting logic + live desktop helpers).

One BuildUpdatedCache call fetches the whole window subtree (TreeScope=Subtree, filtered to
the control view and on-screen elements); pure functions prune, collapse and render it.
Element ids are bound to the latest snapshot of their window: acting on an id re-reads the
live element and fails closed (StaleTarget) if it vanished or changed.
"""
from contextlib import contextmanager, nullcontext
import ctypes, ctypes.wintypes as _wt, os, re, shutil, subprocess, sys, time
from types import SimpleNamespace

try:
    from _ctypes import COMError as _COMError
except ImportError:
    _COMError = OSError

from . import inputs, input_policy

MAX_NAME = 60
INTERACTIVE = {"button", "check box", "combo box", "edit", "hyperlink", "list item", "menu item",
               "radio button", "slider", "spinner", "tab item", "tree item", "data item",
               "split button", "document", "header item"}
DROP = {"scroll bar", "thumb", "separator", "tool tip"}
CANVAS_ROLES = {"pane", "custom", "image", "document"}
CONTAINERS = {"pane", "tool bar", "tab", "group", "custom", "menu bar", "status bar", "title bar",
              "list", "tree", "table", "header", "window"}
ITEM_CONTROLS = {"button", "check box", "combo box", "hyperlink", "menu item", "radio button",
                 "slider", "spinner", "split button", "tab item"}
SHELL_HOSTS = {"shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe", "textinputhost.exe"}  # toasts, flyouts
RISKY = re.compile(r"\b(enviar|send|comprar|buy|pagar|pay|purchase|checkout|eliminar|delete|remove|"
                   r"instalar|install|permitir|allow|transferir|transfer|place order|suscribir|subscribe)\b", re.I)


# Enter in these sends a message: type(enter=True) / key('enter') need run(..., confirm=True).
# Matched against the exe name and the window title (WhatsApp Web lives in a browser title).
CHAT_APPS = re.compile(r"discord|whatsapp|telegram|slack|teams|signal|messenger", re.I)
SECRET_TITLE = re.compile(r"(?<!\w)\.env(?:\.[a-z0-9_-]+)*\b", re.I)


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


def _is_chromium(flat, root_cls=""):
    rc = root_cls or (flat[0].get("cls", "") if flat else "")
    return rc.startswith("Chrome_WidgetWin_") or any((n.get("cls") or "").startswith("Chrome_") for n in flat)


def needs_wake(flat, root_cls=""):
    """True only when a Chromium window still has a childless render host or document node."""
    if not _is_chromium(flat, root_cls):
        return False
    return any((n.get("cls") == "Chrome_RenderWidgetHostHWND" or n["role"] == "document")
               and not n["children"] for n in flat)


def _prune_list(children, win_area, _chromium=False):
    out = []
    for c in children:
        for k in prune(c, win_area, _chromium):
            if out and _is_text_leaf(k) and _is_text_leaf(out[-1]) and len(out[-1]["name"]) < 180:
                out[-1]["name"] += " · " + k["name"]      # merge adjacent text-only siblings
            else:
                out.append(k)
    return out


def prune(node, win_area, _chromium=None):
    """-> list of nodes replacing `node` (0 = dropped, children = flattened)."""
    if _chromium is None:
        _chromium = _is_chromium(flatten(node))
    if node["role"] in DROP or node.get("cls") == "Intermediate D3D Window":
        return []
    node = {**node, "children": _prune_list(node["children"], win_area, _chromium)}
    if node["role"] in CONTAINERS:
        node["value"], node["settable"] = "", False  # legacy MSAA values on containers are noise
        if len(node["children"]) == 1 and node["role"] not in ("window", "list", "tree", "table"):
            return node["children"]                        # merge single-item groups
    has_kids = bool(node["children"])
    if not node["enabled"] and not node["name"] and not node["value"] and not has_kids:
        return []                                              # empty disabled
    x0, y0, x1, y1 = node["rect"]
    if (node["role"] in CANVAS_ROLES and not has_kids
            and not (not _chromium and node["role"] == "document" and node.get("text_pattern"))
            and (x1 - x0) * (y1 - y0) >= 0.2 * win_area):
        return [{**node, "canvas": True}]                      # big childless surface: canvas
    descriptive = node["name"] or node["value"] or node["role"] in INTERACTIVE or node["focused"]
    if descriptive:
        return [node]
    return node["children"]                                    # unnamed container: flatten (or drop)


def _has_controls(node):
    return any(d["role"] in ITEM_CONTROLS or (d["role"] == "edit" and d.get("settable"))
               for d in flatten(node)[1:])


def collapse_lists(node, max_items=25):
    """Fold list/grid item cells into the item line; cap long lists with a summary.
    Rich list items containing interactive controls (forms, cards, nav links) keep their children."""
    kids = [collapse_lists(c, max_items) for c in node["children"]]
    items = [c for c in kids if c["role"] in ("list item", "data item")]
    for it in items:
        if _has_controls(it):
            it["children"] = [c for c in it["children"] if not (_is_text_leaf(c) and c["name"] == it["name"])]
            continue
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
    is_chrome = _is_chromium(flat)
    text_doc = not is_chrome and any(
        n["role"] == "document" and not n["children"] and n.get("text_pattern") for n in flat)
    x0, y0, x1, y1 = win_rect
    area = max(1, (x1 - x0) * (y1 - y0))
    big_canvas = any(
        n.get("canvas")
        and not (not is_chrome and n["role"] == "document" and n.get("text_pattern"))
        and (n["rect"][2] - n["rect"][0]) * (n["rect"][3] - n["rect"][1]) >= 0.4 * area
        for n in flat)
    if text_doc and not big_canvas:
        return False
    useful = [n for n in flat[1:] if n["role"] in INTERACTIVE or (n["role"] == "text" and n["name"])]
    if len(useful) < 5:
        return True
    if any(n["role"] == "document" and n["children"] for n in flat) and len(useful) >= 10:
        return False
    return big_canvas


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
P_INVOKE, P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TOGGLE_OK, P_VALUE_OK = 30031, 30028, 30034, 30036, 30041, 30043
P_TEXT_OK = 30040
P_VALUE, P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE = 30045, 30046, 30070, 30079, 30086
SW_SHOWNOACTIVATE = 4
HWND_BOTTOM = 1
DWMWA_CLOAK = 13
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_ASYNCWINDOWPOS = 0x4000
RDW_INVALIDATE = 0x0001
RDW_ALLCHILDREN = 0x0080
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT = 0x0000
_WINEVENTPROC = ctypes.WINFUNCTYPE(
    None, _wt.HANDLE, _wt.DWORD, _wt.HWND, _wt.LONG, _wt.LONG, _wt.DWORD, _wt.DWORD
)
_ENUMCHILDPROC = ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_u32.GetForegroundWindow.argtypes, _u32.GetForegroundWindow.restype = (), _wt.HWND
_u32.IsWindow.argtypes, _u32.IsWindow.restype = (_wt.HWND,), _wt.BOOL
_u32.SetWindowPos.argtypes = (_wt.HWND, _wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, _wt.UINT)
_u32.SetWindowPos.restype = _wt.BOOL
_u32.SetForegroundWindow.argtypes, _u32.SetForegroundWindow.restype = (_wt.HWND,), _wt.BOOL
_u32.AttachThreadInput.argtypes, _u32.AttachThreadInput.restype = (_wt.DWORD, _wt.DWORD, _wt.BOOL), _wt.BOOL
_u32.SetWinEventHook.argtypes = (
    _wt.DWORD, _wt.DWORD, _wt.HMODULE, _WINEVENTPROC, _wt.DWORD, _wt.DWORD, _wt.DWORD
)
_u32.SetWinEventHook.restype = _wt.HANDLE
_u32.UnhookWinEvent.argtypes, _u32.UnhookWinEvent.restype = (_wt.HANDLE,), _wt.BOOL
_u32.PeekMessageW.argtypes = (ctypes.POINTER(_wt.MSG), _wt.HWND, _wt.UINT, _wt.UINT, _wt.UINT)
_u32.PeekMessageW.restype = _wt.BOOL
_u32.EnumChildWindows.argtypes = (_wt.HWND, _ENUMCHILDPROC, _wt.LPARAM)
_u32.EnumChildWindows.restype = _wt.BOOL
_u32.SendMessageTimeoutW.argtypes = (
    _wt.HWND, _wt.UINT, _wt.WPARAM, _wt.LPARAM, _wt.UINT, _wt.UINT, ctypes.POINTER(ctypes.c_size_t)
)
_u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
_u32.GetWindowLongW.argtypes, _u32.GetWindowLongW.restype = (_wt.HWND, ctypes.c_int), ctypes.c_long
_u32.SetWindowLongW.argtypes, _u32.SetWindowLongW.restype = (_wt.HWND, ctypes.c_int, ctypes.c_long), ctypes.c_long
_u32.SetLayeredWindowAttributes.argtypes, _u32.SetLayeredWindowAttributes.restype = (_wt.HWND, _wt.COLORREF, _wt.BYTE, _wt.DWORD), _wt.BOOL
_u32.GetClientRect.argtypes, _u32.GetClientRect.restype = (_wt.HWND, ctypes.POINTER(_wt.RECT)), _wt.BOOL
_u32.ClientToScreen.argtypes, _u32.ClientToScreen.restype = (_wt.HWND, ctypes.POINTER(_wt.POINT)), _wt.BOOL
_u32.RedrawWindow.argtypes = (_wt.HWND, ctypes.c_void_p, _wt.HANDLE, _wt.UINT)
_u32.RedrawWindow.restype = _wt.BOOL
_u32.NotifyWinEvent.argtypes = (_wt.DWORD, _wt.HWND, _wt.LONG, _wt.LONG)
_u32.NotifyWinEvent.restype = None
try:
    _dwm = ctypes.WinDLL("dwmapi")
    _dwm.DwmSetWindowAttribute.argtypes = (_wt.HWND, _wt.DWORD, ctypes.c_void_p, _wt.DWORD)
    _dwm.DwmSetWindowAttribute.restype = ctypes.c_long
except Exception:
    _dwm = None

_launch_cloaked = set()
_TERMINAL_EXES = {
    "warp.exe", "windowsterminal.exe", "wt.exe", "cmd.exe", "powershell.exe",
    "pwsh.exe", "conhost.exe", "mintty.exe", "alacritty.exe", "wezterm-gui.exe",
}
_SHELL_LAUNCHERS = {"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"}


def _set_cloak(h, on):
    if not _dwm:
        return False
    fn = getattr(_dwm, "DwmSetWindowAttribute", None)
    if not callable(fn) or not _is_window(h):
        return False
    try:
        val = ctypes.c_int(1 if on else 0)
        return fn(_wt.HWND(int(h)), DWMWA_CLOAK, ctypes.byref(val), ctypes.sizeof(val)) == 0
    except Exception:
        return False


def _cmd_exe_name(cmd):
    """Extract normalized lowercase executable basename from a launch command, or None for URIs/compound shells."""
    if not isinstance(cmd, str):
        return None
    s = cmd.lstrip()
    if not s or re.match(r"^[a-z][a-z0-9+.-]*:(?![\\/])", s, re.I):
        return None
    if s[0] == '"':
        end = s.find('"', 1)
        if end == -1:
            return None
        exe_path, rest = s[1:end], s[end + 1:]
    else:
        m = re.match(r"(\S+)(.*)", s, re.S)
        if not m:
            return None
        exe_path, rest = m.group(1), m.group(2)
    base = os.path.basename(exe_path.replace("/", "\\")).lower()
    if not base:
        return None
    if base in _SHELL_LAUNCHERS and rest.strip():
        return None
    return base if "." in base else f"{base}.exe"


def _exe_matches(actual_exe, expected_exe):
    a = (actual_exe or "").strip().lower()
    e = (expected_exe or "").strip().lower()
    if not a or a == "?" or not e:
        return False
    return a == e or os.path.splitext(a)[0] == os.path.splitext(e)[0]


def _chrome_rwh_hwnds(h):
    if not isinstance(h, int) or h <= 0:
        return []
    enum_fn = getattr(_u32, "EnumChildWindows", None)
    if not callable(enum_fn):
        return []
    out = []

    @_ENUMCHILDPROC
    def cb(ch, _):
        try:
            if _class(int(ch)) == "Chrome_RenderWidgetHostHWND":
                out.append(int(ch))
        except Exception:
            pass
        return True

    try:
        enum_fn(int(h), cb, 0)
    except Exception:
        pass
    return out


def _cloaked(h):
    if not _dwm:
        return False
    v = _wt.DWORD()
    try:
        hr = _dwm.DwmGetWindowAttribute(_wt.HWND(h), 14, ctypes.byref(v), ctypes.sizeof(v))  # DWMWA_CLOAKED
        return hr == 0 and bool(v.value)
    except Exception:
        return False


def _class(h):
    fn = getattr(_u32, "GetClassNameW", None)
    if not callable(fn):
        return ""
    buf = ctypes.create_unicode_buffer(256)
    try:
        fn(h, buf, 256)
    except Exception:
        return ""
    return buf.value


def _rect(h):
    r = _wt.RECT()
    return (r.left, r.top, r.right, r.bottom) if _u32.GetWindowRect(h, ctypes.byref(r)) else (0, 0, 0, 0)


def _client_screen_rect(h):
    """Client rect in physical screen coordinates, or None if unavailable (e.g. non-Win32 test stub)."""
    try:
        r, pt = _wt.RECT(), _wt.POINT(0, 0)
        if not _u32.GetClientRect(int(h), ctypes.byref(r)) or not _u32.ClientToScreen(int(h), ctypes.byref(pt)):
            return None
        if r.right <= r.left or r.bottom <= r.top:
            return None
        return (pt.x, pt.y, pt.x + (r.right - r.left), pt.y + (r.bottom - r.top))
    except Exception:
        return None


def _point_in_bg_target_tree(target_h, cx, cy):
    """True when (cx, cy) lies in target_h's client rect or a visible same-PID owned popup's client rect."""
    cr = _client_screen_rect(target_h)
    if cr is None:
        return True  # synthetic/non-Win32 HWND in unit tests
    if cr[0] <= cx < cr[2] and cr[1] <= cy < cr[3]:
        return True
    try:
        pid = _pid(target_h)
        for ph in _top_hwnds():
            if ph == target_h or _pid(ph) != pid or _u32.IsIconic(ph):
                continue
            owner = ph
            owned = False
            for _ in range(8):
                owner = _u32.GetWindow(owner, 4)  # GW_OWNER
                if not owner:
                    break
                if owner == target_h:
                    owned = True
                    break
            if owned:
                pr = _client_screen_rect(ph)
                if pr is not None and pr[0] <= cx < pr[2] and pr[1] <= cy < pr[3]:
                    return True
    except Exception:
        pass
    return False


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
    return bool(owner) and (_class(h) == "#32770" or not _u32.IsWindowEnabled(owner))


def _dialog_of(h):
    """Frontmost dialog owned by h, if any."""
    return next((x for x in _top_hwnds() if x != h and _u32.GetWindow(x, 4) == h and _modal(x)), None)


def _exe(pid):
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return "?"
    try:
        buf, n = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
        ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        return os.path.basename(buf.value) if ok else "?"
    finally:
        k.CloseHandle(h)


def _fg(u32=None):
    api = _u32 if u32 is None else u32
    try:
        fn = getattr(api, "GetForegroundWindow", None)
        return int(fn() or 0) if callable(fn) else 0
    except Exception:
        return 0


def _is_window(h, u32=None):
    api = _u32 if u32 is None else u32
    try:
        fn = getattr(api, "IsWindow", None)
        return bool(fn(int(h))) if callable(fn) else True
    except Exception:
        return False


def _keep_behind_foreground(hwnd, user_fg=None, u32=None):
    api = _u32 if u32 is None else u32
    try:
        h = int(hwnd or 0)
        if h <= 0:
            return False
        fg = int(user_fg) if user_fg else _fg(api)
        if not fg or fg == h:
            return False
        if not _is_window(h, api) or not _is_window(fg, api):
            return False
        swp = getattr(api, "SetWindowPos", None)
        return bool(swp(h, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)) if callable(swp) else False
    except Exception:
        return False


def _restore_bg_zorder(hwnd, user_fg):
    """Best-effort: restore foreground if launch/UIA stole focus and keep hwnd behind user_fg."""
    try:
        h = int(hwnd or 0)
        fg0 = int(user_fg or 0)
    except (TypeError, ValueError):
        return
    if not fg0 or fg0 == h:
        return
    cur_fg = _fg()
    if cur_fg != fg0 and _is_window(fg0):
        attached = []
        cur_tid = 0
        try:
            gwtp = getattr(_u32, "GetWindowThreadProcessId", None)
            attach = getattr(_u32, "AttachThreadInput", None)
            sfw = getattr(_u32, "SetForegroundWindow", None)
            if callable(attach) and callable(gwtp):
                cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
                seen_tids = {cur_tid}
                for w in (cur_fg, fg0):
                    if w:
                        tid = int(gwtp(w, None) or 0)
                        if tid and tid not in seen_tids:
                            seen_tids.add(tid)
                            if attach(cur_tid, tid, True):
                                attached.append(tid)
            if callable(sfw):
                sfw(fg0)
        except Exception:
            pass
        finally:
            for tid in attached:
                try:
                    _u32.AttachThreadInput(cur_tid, tid, False)
                except Exception:
                    pass
    _keep_behind_foreground(h, fg0)


def _is_occluded_hwnd(hwnd):
    """True when opaque non-cloaked top-level windows above hwnd cover its sample viewport points."""
    try:
        h = int(hwnd or 0)
    except (TypeError, ValueError):
        return False
    if h <= 0:
        return False
    tx0, ty0, tx1, ty1 = _rect(h)
    if tx1 <= tx0 + 20 or ty1 <= ty0 + 20:
        return False
    y_view = min(ty1 - 4, ty0 + 160)
    pts = [(tx0 + 8, y_view), (tx1 - 8, y_view), (tx0 + 8, ty1 - 8), (tx1 - 8, ty1 - 8), ((tx0 + tx1) // 2, (ty0 + ty1) // 2)]
    is_ico = getattr(_u32, "IsIconic", None)
    gwl = getattr(_u32, "GetWindowLongW", None)
    for wh in _top_hwnds():
        if wh == h:
            break
        if _cloaked(wh) or (callable(is_ico) and is_ico(wh)):
            continue
        if callable(gwl):
            try:
                if int(gwl(wh, -20) or 0) & 0x20:  # WS_EX_TRANSPARENT
                    continue
            except Exception:
                pass
        wx0, wy0, wx1, wy1 = _rect(wh)
        if wx1 <= wx0 or wy1 <= wy0:
            continue
        pts = [pt for pt in pts if not (wx0 <= pt[0] < wx1 and wy0 <= pt[1] < wy1)]
        if not pts:
            return True
    return False


def _wake_occluded_chromium(hwnd, hold_s=0.05):
    """Nudge an occluded Chromium window's occlusion/AX state WITHOUT ever raising it to HWND_TOP
    or toggling WS_EX_LAYERED (which flashes Chromium's DirectComposition surface over the user's window)."""
    try:
        h = int(hwnd or 0)
    except (TypeError, ValueError):
        return False
    if h <= 0 or not _is_window(h) or _is_fg(h):
        return False
    is_vis = getattr(_u32, "IsWindowVisible", None)
    is_ico = getattr(_u32, "IsIconic", None)
    if (callable(is_vis) and not is_vis(h)) or (callable(is_ico) and is_ico(h)):
        return False
    if not _is_occluded_hwnd(h):
        return False
    fg0 = _fg()
    if fg0 == h:
        return False
    swp = getattr(_u32, "SetWindowPos", None)
    redraw = getattr(_u32, "RedrawWindow", None)
    notify = getattr(_u32, "NotifyWinEvent", None)
    smt = getattr(_u32, "SendMessageTimeoutW", None)
    if not (callable(swp) or callable(redraw) or callable(notify) or callable(smt)):
        return False
    try:
        # Notify Chromium's NativeWindowOcclusionTrackerWin to recompute against OwnTargetInput's HookEnumWindows.
        if callable(notify):
            try:
                notify(EVENT_OBJECT_LOCATIONCHANGE, _wt.HWND(h), 0, 0)
            except Exception:
                pass
        # Trigger frame/occlusion recalculation strictly in place: SWP_NOZORDER | SWP_NOACTIVATE never raises h.
        if callable(swp):
            swp(
                _wt.HWND(h),
                0,
                0,
                0,
                0,
                0,
                SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_FRAMECHANGED | SWP_ASYNCWINDOWPOS,
            )
        if callable(redraw):
            try:
                redraw(_wt.HWND(h), None, None, RDW_INVALIDATE | RDW_ALLCHILDREN)
            except Exception:
                pass
        if callable(smt):
            targets = [h, *_chrome_rwh_hwnds(h)]
            for th in targets:
                try:
                    res = ctypes.c_size_t()
                    smt(int(th), 0x003D, 0, -4, 0x0002, 100, ctypes.byref(res))
                except Exception:
                    pass
        if hold_s and hold_s > 0:
            time.sleep(min(float(hold_s), 0.05))
        return True
    except Exception:
        return False
    finally:
        _restore_bg_zorder(h, fg0)


@contextmanager
def _bg_fg_guard(hwnd):
    """Restore user's foreground window immediately if a background UIA action activates hwnd."""
    fg0 = _fg()
    target = int(hwnd or 0)
    if not fg0 or fg0 == target:
        yield
        return
    try:
        with _bg_launch_hooks(None, fg0) as pump:
            yield
            pump()
    finally:
        _restore_bg_zorder(target, fg0)


def _background_launch_cmd(cmd, home=None):
    """Ensure Chrome/Edge/Brave background launches open a new window using the user's real profile."""
    if not isinstance(cmd, str):
        return cmd
    s = cmd.lstrip()
    if not s or "--new-window" in s.lower():
        return cmd
    if s[0] == '"':
        end = s.find('"', 1)
        if end == -1:
            return cmd
        exe_part, exe_path, rest = s[:end + 1], s[1:end], s[end + 1:]
    else:
        m = re.match(r"(\S+)(.*)", s, re.S)
        if not m:
            return cmd
        exe_part, exe_path, rest = m.group(1), m.group(1), m.group(2)
    base = os.path.basename(exe_path.replace("/", "\\")).lower()
    if base not in ("chrome", "chrome.exe", "msedge", "msedge.exe", "brave", "brave.exe"):
        return cmd
    lead = cmd[:len(cmd) - len(s)]
    return f"{lead}{exe_part} --new-window{rest}"


def _resolve_launch_cmd(cmd):
    """Resolve bare Windows App Paths executable names (e.g. chrome.exe, excel.exe) for WMI/Popen."""
    if not isinstance(cmd, str):
        return cmd
    s = cmd.lstrip()
    if not s or s[0] == '"':
        return cmd
    m = re.match(r"(\S+)(.*)", s, re.S)
    if not m:
        return cmd
    exe, rest = m.group(1), m.group(2)
    if os.path.sep in exe or "/" in exe or os.path.exists(exe) or shutil.which(exe):
        return cmd
    try:
        import winreg
    except ImportError:
        return cmd
    names = (exe,) if exe.lower().endswith((".exe", ".bat", ".cmd", ".com")) else (exe, f"{exe}.exe")
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for name in names:
            try:
                with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}") as key:
                    val, _ = winreg.QueryValueEx(key, "")
                resolved = str(val or "").strip().strip('"')
                if resolved and os.path.exists(resolved):
                    lead = cmd[:len(cmd) - len(s)]
                    return f'{lead}"{resolved}"{rest}'
            except OSError:
                continue
    return cmd


@contextmanager
def _bg_launch_hooks(before_set, user_fg):
    """Watch SHOW/FOREGROUND events while launching in background so new windows don't steal focus."""
    hook_fn = getattr(_u32, "SetWinEventHook", None)
    unhook_fn = getattr(_u32, "UnhookWinEvent", None)
    peek_fn = getattr(_u32, "PeekMessageW", None)
    if not (user_fg and callable(hook_fn) and callable(unhook_fn) and callable(peek_fn)):
        yield lambda: None
        return
    ga_fn = getattr(_u32, "GetAncestor", None)
    cloaked = set()

    @_WINEVENTPROC
    def on_event(hook, event, hwnd, id_object, id_child, tid, ms):
        try:
            if id_object != 0 or id_child != 0 or not hwnd:
                return
            h = int(hwnd)
            if h <= 0 or h == user_fg:
                return
            if event == EVENT_OBJECT_SHOW:
                if before_set is None or h in before_set:
                    return
                if callable(ga_fn) and ga_fn(h, 2) != h:
                    return
                if h not in cloaked and _set_cloak(h, True):
                    cloaked.add(h)
                    _launch_cloaked.add(h)
            _restore_bg_zorder(h, user_fg)
        except Exception:
            pass

    hooks = []
    try:
        events = (EVENT_SYSTEM_FOREGROUND,) if before_set is None else (EVENT_OBJECT_SHOW, EVENT_SYSTEM_FOREGROUND)
        for ev in events:
            try:
                hk = hook_fn(ev, ev, 0, on_event, 0, 0, WINEVENT_OUTOFCONTEXT)
                if hk:
                    hooks.append(hk)
            except Exception:
                pass

        def pump():
            if not hooks:
                return
            msg = _wt.MSG()
            for _ in range(32):
                try:
                    if not peek_fn(ctypes.byref(msg), None, 0, 0, 1):
                        break
                except Exception:
                    break

        yield pump
    finally:
        for hk in hooks:
            try:
                unhook_fn(hk)
            except Exception:
                pass
        for h in list(cloaked):
            _launch_cloaked.discard(h)
            _set_cloak(h, False)
            _restore_bg_zorder(h, user_fg)


def _is_fg(h):
    fg = _fg()
    return bool(h) and (fg == h or _u32.GetAncestor(fg, 3) == h)


def _wait_fg(h, timeout=0.25, step=0.01):
    end = time.monotonic() + timeout
    for _ in range(max(1, int(timeout / step) + 2)):
        if _is_fg(h):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)
    return _is_fg(h)


def _settle_loop(snap, base, settle, now=time.monotonic, sleep=time.sleep, first=None):
    """Wait up to `settle` s until snapshots stop changing after a mutation."""
    t_call = now()
    res = first if first is not None else snap()
    snap_dt = max(0.0, now() - t_call)
    lines = res["lines"]
    if settle <= 0:
        return res
    changed = lines != base
    t0 = now()
    quiet_until = t0 + min(0.08 if snap_dt >= 0.08 else 0.12, settle)  # quiet window: a UI that has not changed yet gets 120 ms more
    t_end = t_call + settle
    for _ in range(max(1, int(settle / 0.08) + 2)):
        cur = now()
        if cur >= t_end or not (changed or cur < quiet_until):
            break
        sleep(min(0.08, max(0.0, t_end - cur)))
        nxt = snap()
        nxt_lines = nxt["lines"]
        if changed and nxt_lines == lines:
            return nxt
        changed = changed or nxt_lines != base
        res, lines = nxt, nxt_lines
    return res


def _is_chromium_dom_field(rec):
    return isinstance(rec, dict) and rec.get("cls") == "" and _class(rec.get("hwnd") or 0).startswith("Chrome_WidgetWin_")


class Desk:
    acted = False

    def __init__(self, deny=()):
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient
        self.auto, self.deny = auto, [d.lower() for d in deny]
        self.reg = Registry()
        self.last = {}          # hwnd -> {id: line} at last observe (diff baseline)
        self.flat = {}          # hwnd -> nodes of the latest snapshot (find() cache)
        self.canvas = {}        # hwnd -> canvas-like at the latest observe (after_action skips its diff)
        self._wcache = {}       # hwnd -> Control cache (purged when closed)
        self._snap_cost = {}    # hwnd -> last snapshot cost in seconds
        self._canvas_t = {}     # hwnd -> monotonic time of last canvas verdict
        self.win = None         # current target window (uiautomation Control)
        self.before = set()     # top-level windows before the current action
        self.hidden = set()     # our own overlay windows
        self.acted = False      # helper mutated (or tried to mutate) the UI since mark()
        self.confirmed = False  # guardian: risky actions allowed for this run
        self.stop = lambda: None
        self.ct = dict(auto.ControlTypeNames)
        ia = _AutomationClient.instance().IUIAutomation
        cr = ia.CreateCacheRequest()
        for pid in (P_RID, P_RECT, P_PID, P_TYPE, P_NAME, P_FOCUS, P_ENABLED, P_CLASS, P_INVOKE,
                    P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TEXT_OK, P_TOGGLE_OK, P_VALUE_OK, P_VALUE,
                    P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE):
            cr.AddProperty(pid)
        cr.TreeScope = 7  # element + children + descendants, in one cross-process call
        cr.TreeFilter = ia.CreateAndCondition(ia.ControlViewCondition, ia.CreatePropertyCondition(30022, False))
        self.cr = cr

    # --- windows ---
    @staticmethod
    def _bg_mark(live, click=False):
        """Show where a UIA helper acts: the drawn agent cursor glides to the element's centre (visual only)."""
        if live and live.get("rect"):
            x0, y0, x1, y1 = live["rect"]
            if x1 > x0 and y1 > y0:
                from . import background_mode as mode
                mode.mark((x0 + x1) // 2, (y0 + y1) // 2, click)

    @staticmethod
    def _bg_focus_hint(session, live):
        """Posted route: keys follow the element a UIA helper just used (virtual focus)."""
        Desk._bg_mark(live)
        focus_at = getattr(session, 'focus_at', None)
        if callable(focus_at) and live and live.get("rect"):
            x0, y0, x1, y1 = live["rect"]
            if x1 > x0 and y1 > y0:
                try:
                    focus_at((x0 + x1) // 2, (y0 + y1) // 2)
                except Exception:
                    pass

    def _bg_session(self):
        if input_policy.is_normal() or input_policy._mode != 'background' or getattr(self, 'reg', None) is None:
            return None
        from . import background_mode as mode
        return mode._state['sessions'].get(mode._state['current'])

    @staticmethod
    def _active_bg_session():
        if input_policy.is_normal() or input_policy._mode != 'background':
            return None
        from . import background_mode as mode
        return mode._state['sessions'].get(mode._state['current'])

    def _can_bg_auto_engage(self):
        return input_policy._mode == 'background' and (
            self._active_bg_session() is not None or input_policy.is_background_only()
        )

    def _ensure_bg_authorized(self, operation, recover_disarmed=False):
        """Return active session (or True in background-idle), or raise BackgroundBlockedError."""
        if input_policy._mode == 'background':
            session = self._active_bg_session()
            if session is not None:
                return session
            if input_policy.is_background_only():
                return True
        elif recover_disarmed and input_policy._mode == 'disarmed' and input_policy.is_background_only():
            from . import background_mode
            srv = sys.modules.get('winhands.server')
            killed = bool(srv and srv.state.get('killed'))
            problem = str(background_mode._state.get('problem') or '')
            leftover = background_mode._state.get('leftover')
            leftover_alive = (
                leftover is not None and getattr(leftover, '_child', None) is not None
                and leftover._child.poll() is None
            )
            if not killed and 'Killed' not in problem and not leftover_alive and not background_mode._state.get('pins'):
                background_mode.input_mode('normal')
                if input_policy._mode == 'background':
                    return True
        input_policy.require_normal(operation)

    def _hwnds(self):
        """Visible, non-cloaked top-level candidate hwnds in Win32 Z-order."""
        if not input_policy.is_normal() and input_policy._mode != 'background':
            input_policy.require_normal('legacy window discovery')
        hidden = getattr(self, "hidden", ())
        out = []
        for h in _top_hwnds():
            if h in hidden or (_cloaked(h) and h not in _launch_cloaked):
                continue
            if _modal(h) or _class(h) == "#32768" or (_title(h).strip() and _exe(_pid(h)).lower() not in SHELL_HOSTS):
                out.append(h)
        return out

    def _ctrl(self, h):
        cache = getattr(self, "_wcache", None)
        if cache is None:
            cache = self._wcache = {}
        w = cache.get(h)
        if w is None:
            try:
                w = self.auto.ControlFromHandle(h)
            except Exception:
                return None
            if w:
                cache[h] = w
        return w

    def _wins(self):
        if not input_policy.is_normal() and input_policy._mode != 'background':
            input_policy.require_normal('legacy window discovery')
        hwnds = self._hwnds()
        live = set(hwnds)
        cache = getattr(self, "_wcache", None)
        if cache is not None:
            for k in list(cache):
                if k not in live:
                    cache.pop(k, None)
        out = {}
        for h in hwnds:
            w = self._ctrl(h)
            if w:
                out[h] = w
        return out

    @staticmethod
    def _usable(w):
        """A real app window: readable, titled, and not a shell toast/flyout that popped up meanwhile."""
        try:
            return bool(w.Name and w.Name.strip()) and _exe(w.ProcessId).lower() not in SHELL_HOSTS
        except Exception:
            return False

    @staticmethod
    def _alive(w):
        try:
            return w is not None and bool(_u32.IsWindow(w.NativeWindowHandle))
        except Exception:
            return False

    def _guard(self, w):
        name = w.Name or ""
        low = name.lower()
        if any(d in low for d in getattr(self, "deny", ())) or SECRET_TITLE.search(name):
            raise PermissionError(f"window {w.Name!r} is on the denylist")

    def target_hwnd(self):
        """hwnd of the current target window, 0 when none/closed; never raises, never reads a tree."""
        try:
            w = getattr(self, "win", None)
            return int(w.NativeWindowHandle) if self._alive(w) else 0
        except Exception:
            return 0

    def is_canvas(self, hwnd=None):
        """Latest canvas-like verdict (default: current target); False when unknown."""
        h = self.target_hwnd() if hwnd is None else hwnd
        if not h:
            return False
        return bool(getattr(self, "canvas", {}).get(h, False))

    def resolve(self, target=None):
        """hwnd int, title substring, or None (current target, else foreground window)."""
        if not input_policy.is_normal():
            session = self._bg_session()
            if session is None:
                input_policy.require_normal('legacy target resolution')
            from . import background_actions, background_mode as mode
            background_actions._validate(session)
            pinned = int(session.identity.target_hwnd)
            if target is not None:
                if isinstance(target, int) or (isinstance(target, str) and target.isascii() and target.isdecimal()):
                    if mode._hwnd(target) != session.identity.target_hwnd:
                        raise input_policy.BackgroundBlockedError('Target differs from current authorized window')
                elif str(target).lower() not in _title(pinned).lower():
                    raise input_policy.BackgroundBlockedError('Target differs from current authorized window')
            w = self.auto.ControlFromHandle(pinned)
            if not w:
                raise LookupError(f"no window with hwnd {pinned}")
            self._guard(w)
            return w
        if isinstance(target, int):
            try:
                w = self.auto.ControlFromHandle(target)
            except Exception:
                w = None
            if not w:
                if getattr(self, "reg", None) and target in self.reg.rec:
                    raise LookupError(f"{target} is an element id, not a window hwnd; pass window hwnd or title")
                raise LookupError(f"no window with hwnd {target}")
        elif target:
            t = target.lower()
            hs = [h for h in self._hwnds() if (nm := _title(h).strip()) and t in nm.lower()
                  and _exe(_pid(h)).lower() not in SHELL_HOSTS]
            if not hs:  # Win32 fallback in case a window was transiently filtered
                hs = [h for h in _enum_titles(t) if h not in getattr(self, "hidden", ())
                      and _title(h).strip() and _exe(_pid(h)).lower() not in SHELL_HOSTS]
            if not hs:
                raise LookupError(f"no window matching {target!r}; see windows()")
            fg = _u32.GetForegroundWindow()
            h = fg if fg in hs else hs[0]
            w = self._ctrl(h)
            if not w or not self._usable(w):
                ws = [c for x in hs if (c := self._ctrl(x)) and self._usable(c)]
                if not ws:
                    raise LookupError(f"no window matching {target!r}; see windows()")
                w = next((x for x in ws if x.NativeWindowHandle == fg), ws[0])
        elif self._alive(self.win):
            w = self.win
        else:
            w = self.auto.GetForegroundControl().GetTopLevelControl()
        for _ in range(4):  # a modal dialog disables its owner: act on the dialog (pickers can nest a confirm box)
            if _u32.IsWindowEnabled(w.NativeWindowHandle):
                break
            dlg = _dialog_of(w.NativeWindowHandle)
            if not dlg:
                break
            w = self.auto.ControlFromHandle(dlg)
        self._guard(w)
        return w

    @staticmethod
    def _info(w):
        return {"title": w.Name or "", "hwnd": w.NativeWindowHandle, "exe": _exe(w.ProcessId)}

    def target_info(self):
        input_policy.require_normal('unpinned target metadata')
        return self._info(self.win) if self._alive(self.win) else None

    def foreground_info(self):
        """Top-level window that has the keyboard focus right now (where keys really land)."""
        input_policy.require_normal('foreground metadata')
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
        if getattr(self, 'confirmed', False):
            return
        if not input_policy.is_normal():
            from .background_actions import _action
            with _action() as session:
                identity = session.identity
                title, exe = _title(int(identity.target_hwnd)), _exe(identity.target_pid)
                if not exe:
                    raise GuardBlocked('Cannot identify the pinned chat target; Enter blocked')
                if is_chat(exe, title):
                    raise GuardBlocked(f'Enter would go to chat app {title!r} ({exe}): '
                                       'ask the user, then run(..., confirm=True)')
            return
        for i in (self.foreground_info(), self._info(w or self.resolve())):
            if i and is_chat(i["exe"], i["title"]):
                raise GuardBlocked(f"Enter would go to chat app {i['title']!r} ({i['exe']}): "
                                   "ask the user, then run(..., confirm=True)")

    def menu(self, *path, target=None):
        """Run a classic Win32 menu command by its item names, e.g. menu("Archivo", "Abrir..."): reads the window's
        menu bar and posts WM_COMMAND, so it needs no focus, no visible menu and no locale-dependent shortcut
        (works on a covered or background window). Names match ignoring '&', the shortcut text and case
        (a prefix is enough). Returns the command text. Raises LookupError when the window has no such menu."""
        if not path:
            raise ValueError('menu() needs the item names, e.g. menu("File", "Open...")')
        if target is None and not input_policy.is_normal():
            from . import background_mode as mode
            cur = mode._state['current']
            h = int(cur) if cur else self.target_hwnd()
        else:
            h = self.resolve(target).NativeWindowHandle
        if not h:
            raise LookupError("no target window; background('App') or app(cmd) first")
        self._guard(SimpleNamespace(Name=_title(h)))
        u = ctypes.WinDLL("user32", use_last_error=True)
        W = ctypes.wintypes
        u.GetMenu.argtypes, u.GetMenu.restype = (W.HWND,), W.HMENU
        u.GetSubMenu.argtypes, u.GetSubMenu.restype = (W.HMENU, ctypes.c_int), W.HMENU
        u.GetMenuItemCount.argtypes, u.GetMenuItemCount.restype = (W.HMENU,), ctypes.c_int
        u.GetMenuItemID.argtypes, u.GetMenuItemID.restype = (W.HMENU, ctypes.c_int), W.UINT
        u.GetMenuStringW.argtypes = (W.HMENU, W.UINT, W.LPWSTR, ctypes.c_int, W.UINT)
        u.PostMessageW.argtypes, u.PostMessageW.restype = (W.HWND, W.UINT, W.WPARAM, W.LPARAM), W.BOOL
        clean = lambda t: t.split("	")[0].replace("&", "").strip().rstrip(".…").lower()
        menu, item_id, label = u.GetMenu(h), None, ""
        if not menu:
            raise LookupError(f"window {h} has no classic menu bar; use click(name=..., role='menu item')")
        for depth, want in enumerate(path):
            want_c = clean(want)
            items = []
            for i in range(u.GetMenuItemCount(menu)):
                buf = ctypes.create_unicode_buffer(256)
                u.GetMenuStringW(menu, i, buf, 256, 0x400)  # MF_BYPOSITION
                items.append((i, buf.value))
            hit = next((x for x in items if clean(x[1]) == want_c), None) or                 next((x for x in items if want_c and clean(x[1]).startswith(want_c)), None)
            if hit is None:
                raise LookupError(f"no menu item {want!r}; items: {[clean(t) for _, t in items if t]}")
            label = hit[1]
            if depth < len(path) - 1:
                menu = u.GetSubMenu(menu, hit[0])
                if not menu:
                    raise LookupError(f"menu item {want!r} has no submenu")
            else:
                item_id = u.GetMenuItemID(menu, hit[0])
                if item_id in (0, 0xFFFFFFFF):
                    raise LookupError(f"menu item {want!r} opens a submenu; name its item too")
        if risky(clean(label)) and not self.confirmed:
            raise GuardBlocked(f"menu {label!r} is risky: ask the user, then run(..., confirm=True)")
        self.acted = True
        if not u.PostMessageW(h, 0x0111, item_id, 0):  # WM_COMMAND, as the menu itself would send
            raise RuntimeError(f"could not post the menu command to window {h}")
        return clean(label)

    def windows(self):
        """Top-level windows: hwnd, title, exe, bounds, state."""
        if not input_policy.is_normal() and input_policy._mode != 'background':
            input_policy.require_normal('legacy window discovery')
        session = self._active_bg_session()
        fg = _fg() if input_policy.is_normal() else 0
        pinned = int(session.identity.target_hwnd) if session is not None else 0
        out = []
        for h in self._hwnds():
            title = _title(h)
            if not title:
                continue
            l, t, r, b = _rect(h)
            st = "min" if _u32.IsIconic(h) else "max" if _u32.IsZoomed(h) else "normal"
            tag = " foreground" if h == fg else " pinned" if h == pinned else ""
            out.append(f'hwnd={h} "{_clip(title)}" exe={_exe(_pid(h))} [{l},{t},{r},{b}] {st}{tag}')
        return "\n".join(out)

    def mark(self):
        self.before = set(self._hwnds())
        self.acted = False

    def _popups(self, w):
        """Owned dialogs and same-process menus shown as separate top-level windows."""
        h, pid, out = w.NativeWindowHandle, w.ProcessId, []
        for ph in self._hwnds():
            if ph != h and not _modal(ph) and (_u32.GetAncestor(ph, 3) == h or
                                               (_pid(ph) == pid and _class(ph) == "#32768")):
                p = self._ctrl(ph)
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
        role = role_name(self.ct.get(e.CachedControlType, "CustomControl"))
        exp = v(P_EXPAND) if v(P_EXPAND_OK, False) else None
        tog = v(P_TOGGLE) if v(P_TOGGLE_OK, False) else None
        sel = v(P_SELECTED) if v(P_SEL_OK, False) else None
        val = v(P_VALUE, "") if v(P_VALUE_OK, False) else ""
        rid = v(P_RID, None)
        return {"rid": tuple(rid) if rid else (id(e),),
                "role": role,
                "name": e.CachedName or "", "value": str(val or ""),
                "rect": (r.left, r.top, r.right, r.bottom), "focused": bool(e.CachedHasKeyboardFocus),
                "enabled": bool(e.CachedIsEnabled), "selected": bool(sel) if sel is not None else None,
                "checked": {0: "off", 1: "on", 2: "mixed"}.get(tog),
                "expanded": {0: False, 1: True, 2: True}.get(exp),
                "settable": bool(v(P_VALUE_OK, False)) and not v(P_READONLY, True),
                "scrollable": bool(v(P_SCROLL_OK, False)), "invoke": bool(v(P_INVOKE, False)),
                "text_pattern": bool(v(P_TEXT_OK, False)) if role == "document" else False,
                "cls": e.CachedClassName or "", "el": e, "children": []}

    def _walk(self, e):
        n = self._node(e)
        kids = e.GetCachedChildren()
        if kids:
            n["children"] = [self._walk(kids.GetElement(i)) for i in range(kids.Length)]
        return n

    def _minimal_tree(self, w, note=""):
        try:
            h = w.NativeWindowHandle
        except Exception:
            h = 0
        l, t, r, b = _rect(h) if h else (0, 0, 0, 0)
        if (l, t, r, b) == (0, 0, 0, 0):
            try:
                br = w.BoundingRectangle
                l, t, r, b = br.left, br.top, br.right, br.bottom
            except Exception:
                pass
        name = _title(h) if h else ""
        if not name:
            try:
                name = w.Name or ""
            except Exception:
                name = ""
        cls = (_class(h) if h else "") or getattr(w, "ClassName", "")
        return {"rid": (h or id(w),), "role": "window", "name": name, "value": note,
                "rect": (l, t, r, b), "focused": False, "enabled": True, "selected": None,
                "checked": None, "expanded": None, "settable": False, "scrollable": False,
                "invoke": False, "text_pattern": False, "cls": cls, "el": getattr(w, "Element", w),
                "canvas": True, "children": []}

    def _tree(self, w):
        h = getattr(w, "NativeWindowHandle", 0)
        cls = _class(h) if h else ""
        if not cls:
            try:
                cls = w.ClassName or ""
            except Exception:
                cls = ""
        if cls in ("Progman", "WorkerW"):
            return self._minimal_tree(w)
        try:
            raw = self._walk(w.Element.BuildUpdatedCache(self.cr))
        except _COMError as e:
            return self._minimal_tree(w, note=f"UIA error: {e}")
        woke_occluded = False
        for attempt in range(5):
            flat = flatten(raw)
            r_cls = raw.get("cls", "")
            is_cr = _is_chromium(flat, r_cls)
            missing_doc = is_cr and not any(n["role"] == "document" and n["children"] for n in flat)
            if not (needs_wake(flat, r_cls) or missing_doc):
                break
            woke = False
            rwh = next((n for n in flat if (n.get("cls") == "Chrome_RenderWidgetHostHWND" or n["role"] == "document")
                        and not n["children"]), None)
            rwh_hwnds = list(_chrome_rwh_hwnds(h)) if missing_doc else []
            if rwh is not None:
                try:
                    rwh["el"].GetUpdatedCache(self.cr)
                    woke = True
                except Exception:
                    pass
                try:
                    rh = int(getattr(rwh["el"], "CurrentNativeWindowHandle", 0) or 0)
                    if rh > 0 and rh not in rwh_hwnds:
                        rwh_hwnds.append(rh)
                except Exception:
                    pass
            if missing_doc:
                for child_h in rwh_hwnds:
                    smt = getattr(_u32, "SendMessageTimeoutW", None)
                    if callable(smt):
                        try:
                            res = ctypes.c_size_t()
                            smt(int(child_h), 0x003D, 0, -4, 0x0002, 100, ctypes.byref(res))
                            woke = True
                        except Exception:
                            pass
                    try:
                        auto = getattr(self, "auto", None)
                        if auto is not None and callable(getattr(auto, "ControlFromHandle", None)):
                            ctl = auto.ControlFromHandle(child_h)
                            if ctl is not None and getattr(ctl, "Element", None) is not None:
                                ctl.Element.GetUpdatedCache(self.cr)
                                woke = True
                    except Exception:
                        pass
                if not woke_occluded and not input_policy.is_normal() and _wake_occluded_chromium(h):
                    woke_occluded = True
                    woke = True
            if not woke:
                break
            time.sleep(0.02 if attempt == 0 else 0.05)
            try:
                raw = self._walk(w.Element.BuildUpdatedCache(self.cr))
            except _COMError:
                break
        x0, y0, x1, y1 = raw["rect"]
        raw["children"] = _prune_list(raw["children"], max(1, (x1 - x0) * (y1 - y0)),
                                      _is_chromium(flatten(raw), raw.get("cls", "")))
        return collapse_lists(raw)

    def _snap(self, w):
        """Tree of the window + its popups; assigns ids (snapshot-bound) -> (trees, flat)."""
        trees = [self._tree(w)] + [self._tree(p) for p in self._popups(w)]
        flat = [n for t in trees for n in flatten(t)]
        self.reg.assign(w.NativeWindowHandle, flat)
        self.flat[w.NativeWindowHandle] = flat
        return trees, flat

    def _take(self, w, now=time.monotonic):
        h = w.NativeWindowHandle
        t0 = time.perf_counter()
        trees, flat = self._snap(w)
        cost = time.perf_counter() - t0
        if not hasattr(self, "_snap_cost"):
            self._snap_cost = {}
        if not hasattr(self, "_canvas_t"):
            self._canvas_t = {}
        self._snap_cost[h] = cost
        self._canvas_t[h] = now()
        r = trees[0]["rect"]
        canvas_map = getattr(self, "canvas", None)
        if canvas_map is None:
            canvas_map = self.canvas = {}
        canvas = canvas_map[h] = canvas_like(flatten(trees[0]), r)
        return {"trees": trees, "flat": flat, "lines": self.reg.lines(flat),
                "canvas": canvas, "hwnd": h, "rect": r, "exe": _exe(w.ProcessId), "title": w.Name or ""}

    def _format_obs(self, s, mode="tree", base=None, canvas_hint=True):
        h, r = s["hwnd"], s["rect"]
        head = f'window "{_clip(s["title"])}" hwnd={h} exe={s["exe"]} [{r[0]},{r[1]},{r[2]},{r[3]}]'
        if mode == "diff" and base is not None:
            body = diff(base, s["lines"])
        else:
            body = "\n".join(render(t, self.reg) if i == 0 else "popup:\n" + render(t, self.reg, 1)
                             for i, t in enumerate(s["trees"]))
            focused = next((self.reg.id_of(n) for n in s["flat"] if n["focused"]), None)
            if focused:
                body += f"\nfocused: {focused}"
        if s["canvas"]:
            body += ("\n(canvas/low-a11y window: pixels matter -> observe(mode='shot'|'ocr'))"
                     if canvas_hint else "\n(canvas)")
        return head + "\n" + body

    def observe(self, target=None, mode="tree"):
        """-> dict(text, canvas, hwnd, rect, exe)."""
        try:
            w = self.resolve(target)
        except input_policy.BackgroundBlockedError:
            if target is None or not self._can_bg_auto_engage():
                raise
            self.background(target)
            w = self.resolve(int(self.win.NativeWindowHandle))
        self.win = w
        s = self._take(w)
        h = s["hwnd"]
        if not hasattr(self, "last"):
            self.last = {}
        base = self.last.get(h) if mode == "diff" else None
        text = cap_lines(self._format_obs(s, mode=mode, base=base, canvas_hint=True), 150)
        self.last[h] = s["lines"]
        return {"text": text, "canvas": s["canvas"], "hwnd": h, "rect": s["rect"], "exe": s["exe"]}

    def after_action(self, acted=True, settle=1.0, _clock=None, _sleep=None):
        """Validate step: settled full tree of a new unrelated window, else settled diff of target (+popups)."""
        input_policy.require_normal('legacy post-action retargeting')
        now = _clock or time.monotonic
        sleep = _sleep or time.sleep
        if not hasattr(self, "last"):
            self.last = {}
        if not hasattr(self, "canvas"):
            self.canvas = {}
        if acted and settle > 0:
            sleep(min(0.05, settle))
        before = getattr(self, "before", None) or ()
        new_hs = [x for x in self._hwnds() if x not in before]
        alive = self._alive(self.win)
        cur_h = self.win.NativeWindowHandle if alive else 0
        picked = None
        if new_hs and alive:
            owned = {x for x in new_hs if _u32.GetAncestor(x, 3) == cur_h and not _modal(x)}  # menus get diffed
            other = [x for x in new_hs if x not in owned]
            if other:
                fg = _u32.GetForegroundWindow()
                picked = fg if fg in other else other[-1]
        elif new_hs:
            fg = _u32.GetForegroundWindow()
            picked = fg if fg in new_hs else new_hs[-1]
        if picked is not None:
            w = self._ctrl(picked)
            if w is not None:
                self._guard(w)
                self.win = w
                s = _settle_loop(lambda: self._take(w, now), self.last.get(picked, {}),
                                 settle if acted else 0.0, now, sleep)
                self.last[picked] = s["lines"]
                return cap_lines(self._format_obs(s, mode="tree", canvas_hint=False))
        if not alive:
            self.win = None
            w = self.resolve()
            self.win = w
            nh = w.NativeWindowHandle
            s = _settle_loop(lambda: self._take(w, now), self.last.get(nh, {}),
                             settle if acted else 0.0, now, sleep)
            self.last[nh] = s["lines"]
            return "target window closed\n" + cap_lines(self._format_obs(s, mode="tree", canvas_hint=False))
        w = self.win
        if self.canvas.get(cur_h):
            cost = getattr(self, "_snap_cost", {}).get(cur_h, 0.0)
            last_t = getattr(self, "_canvas_t", {}).get(cur_h, 0.0)
            if cost >= 0.06 and (now() - last_t) < 2.0:
                title = _title(cur_h) or getattr(w, "Name", "") or ""
                return f'window "{_clip(title)}" (canvas: tree diff skipped)'
            s = self._take(w, now)
            has_base = cur_h in self.last
            base = self.last.get(cur_h, {})
            if not s["canvas"]:
                if acted and settle > 0:
                    s = _settle_loop(lambda: self._take(w, now), base, settle, now, sleep, first=s)
                self.last[cur_h] = s["lines"]
                return self._format_obs(s, mode="diff" if has_base else "tree", base=base, canvas_hint=False)
            self.last[cur_h] = s["lines"]
            if has_base:
                dtext = diff(base, s["lines"])
                if dtext == "(no change)":
                    return f'window "{_clip(s["title"])}" (canvas: no tree change)'
                return f'window "{_clip(s["title"])}" hwnd={cur_h} exe={s["exe"]} (canvas)\n{dtext}'
            return self._format_obs(s, mode="tree", canvas_hint=False)
        has_base = cur_h in self.last
        base = self.last.get(cur_h, {})
        s = _settle_loop(lambda: self._take(w, now), base, settle if acted else 0.0, now, sleep)
        self.last[cur_h] = s["lines"]
        return self._format_obs(s, mode="diff" if has_base else "tree", base=base, canvas_hint=False)

    def after_action_bg(self, acted=True, settle=1.0, _clock=None, _sleep=None):
        """Pinned-only post-action settle/diff for background mode; never touches foreground or foreign windows."""
        session = self._active_bg_session()
        if session is None:
            return ""
        now = _clock or time.monotonic
        sleep = _sleep or time.sleep
        if not hasattr(self, "last"):
            self.last = {}
        if not hasattr(self, "canvas"):
            self.canvas = {}
        pinned = int(session.identity.target_hwnd)
        if not _is_window(pinned):
            return ""
        w = self._ctrl(pinned)
        if not w:
            return ""
        if acted and settle > 0:
            sleep(min(0.05, settle))
        if self.canvas.get(pinned):
            cost = getattr(self, "_snap_cost", {}).get(pinned, 0.0)
            last_t = getattr(self, "_canvas_t", {}).get(pinned, 0.0)
            if cost >= 0.06 and (now() - last_t) < 2.0:
                return ""
        has_base = pinned in self.last
        base = self.last.get(pinned, {})
        try:
            s = _settle_loop(lambda: self._take(w, now), base, settle if acted else 0.0, now, sleep)
        except Exception:
            return ""
        self.last[pinned] = s["lines"]
        if s["canvas"] and has_base:
            dtext = diff(base, s["lines"])
            if dtext == "(no change)":
                return ""
            return cap_lines(f'window "{_clip(s["title"])}" hwnd={pinned} exe={s["exe"]} (canvas)\n{dtext}')
        return cap_lines(self._format_obs(s, mode="diff" if has_base else "tree", base=base, canvas_hint=False))

    # --- element access (fail closed) ---
    def _rec(self, i):
        rec = self.reg.rec.get(i)
        if rec is None:
            raise StaleTarget(f"unknown id {i}; observe first")
        if i not in self.reg.current.get(rec["hwnd"], ()):
            raise StaleTarget(f"id {i} is not in the latest snapshot; observe again")
        return rec

    def _live(self, rec):
        e = rec["el"]
        try:
            r = e.CurrentBoundingRectangle
            return {"role": role_name(self.ct.get(e.CurrentControlType, "CustomControl")),
                    "name": e.CurrentName or "", "rect": (r.left, r.top, r.right, r.bottom)}
        except Exception:
            return None

    def _checked(self, i, need_rect=False):
        session = self._bg_session()
        if not input_policy.is_normal() and session is None:
            input_policy.require_normal('unpinned live element access')
        if session is not None and i in self.reg.rec and self.reg.rec[i]["hwnd"] != int(session.identity.target_hwnd):
            raise input_policy.BackgroundBlockedError('Element does not belong to current authorized window')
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
        if not hits and input_policy.is_normal():
            before = getattr(self, "before", ())
            for oh in self._hwnds():
                if oh not in before and oh != h:
                    x = self._ctrl(oh)
                    if not x:
                        continue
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
        if not input_policy.is_normal() and self._bg_session() is None:
            input_policy.require_normal('legacy UIA control access')
        return self.auto.Control.CreateControlFromElement(rec["el"])

    def _top_of(self, rec):
        return self._ctrl(rec["hwnd"])

    def _front(self, w=None):
        """Keys go to the foreground window: bring the target there (keeps maximized state).
        When Windows' foreground lock refuses, the last resort minimizes then restores/maximizes
        the window (it flickers); if that fails too, raises and sends no input."""
        input_policy.require_normal('legacy window activation')
        w = w or self.resolve()
        h = w.NativeWindowHandle
        if _is_fg(h):
            return
        inputs.touch()  # stealing the foreground is real input: shared-mode guard applies
        if _u32.IsIconic(h):
            _u32.ShowWindow(h, 9)  # SW_RESTORE
        if not (_u32.SetForegroundWindow(h) and _wait_fg(h)):
            if not _is_fg(h):
                zoomed = _u32.IsZoomed(h)
                _u32.ShowWindow(h, 6)                    # SW_MINIMIZE: lifts the foreground lock
                _u32.ShowWindow(h, 3 if zoomed else 9)   # SW_MAXIMIZE / SW_RESTORE
                _u32.SetForegroundWindow(h)
                _wait_fg(h)
        if not _is_fg(h):
            raise RuntimeError(f"could not bring {w.Name!r} to front; input not sent")

    def _try_semantic_click(self, rec):
        try:
            if rec.get("invoke"):
                self._ctl(rec).GetInvokePattern().Invoke(waitTime=0)
                return True
            if rec.get("checked") is not None:
                self._ctl(rec).GetTogglePattern().Toggle(waitTime=0)
                return True
            if rec["role"] == "radio button" and rec.get("selected") is not None:
                self._ctl(rec).GetSelectionItemPattern().Select(waitTime=0)
                return True
            if rec.get("expanded") is not None and rec["role"] in ("menu item", "split button", "combo box", "tree item"):
                pat = self._ctl(rec).GetExpandCollapsePattern()   # menu bars live in the non-client area
                (pat.Collapse if rec["expanded"] else pat.Expand)(waitTime=0)
                return True
        except Exception:
            return False
        return False

    def _scroll_if_offscreen(self, target_h, i, rec, live):
        x0, y0, x1, y1 = live["rect"]
        empty = x1 <= x0 or y1 <= y0
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if empty or not _point_in_bg_target_tree(target_h, cx, cy):
            try:
                with _bg_fg_guard(target_h):
                    pat = self._ctl(rec).GetScrollItemPattern()
                    if pat:
                        pat.ScrollIntoView(waitTime=0)
                rec, post = self._checked(i)
                px0, py0, px1, py1 = post["rect"]
                if px1 > px0 and py1 > py0:
                    rec["rect"] = post["rect"]
                    live = post
            except Exception:
                pass
        return rec, live

    def _bg_target_point(self, target_h, i, rec, live):
        """Resolve a verified in-bounds click/scroll point inside target_h or its owned popups.
        Never returns (0, 0) from an empty rect; tries ScrollIntoView once before failing closed."""
        rec, live = self._scroll_if_offscreen(target_h, i, rec, live)
        rec, live = self._checked(i, need_rect=True)
        x0, y0, x1, y1 = live["rect"]
        if x1 <= x0 or y1 <= y0:
            raise StaleTarget(f"id {i} has empty bounding rectangle; observe again")
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        if not _point_in_bg_target_tree(target_h, cx, cy):
            raise StaleTarget(f"id {i} at ({cx},{cy}) is outside pinned target client bounds; scroll or observe again")
        return cx, cy

    # --- actions (REPL helpers) ---
    def click(self, id=None, name=None, role=None, button="left", double=False):
        """Invoke when the element supports it (works in background), else a real mouse click."""
        if not input_policy.is_normal():
            if self._bg_session() is None:
                input_policy.require_normal('legacy UIA click')
            from .background_actions import _action
            with _action() as session:
                self.stop()
                target_h = int(session.identity.target_hwnd)
                self._guard(SimpleNamespace(Name=_title(target_h)))
                i = self._id(id, name, role)
                rec, live = self._checked(i)
                if risky(rec["name"]) and not self.confirmed:
                    raise GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")
                rec, live = self._scroll_if_offscreen(target_h, i, rec, live)
                if button == "left" and not double and (
                    rec.get("invoke") or rec.get("checked") is not None
                    or (rec["role"] == "radio button" and rec.get("selected") is not None)
                    or (rec.get("expanded") is not None and rec["role"] in ("menu item", "split button", "combo box", "tree item"))
                ):
                    self._bg_mark(live, click=True)
                    with _bg_fg_guard(target_h):
                        if self._try_semantic_click(rec):
                            return
                cx, cy = self._bg_target_point(target_h, i, rec, live)
                with _bg_fg_guard(target_h):
                    inputs.click_at(cx, cy, button, 2 if double else 1)
                return
        self.stop()
        i = self._id(id, name, role)
        rec, _ = self._checked(i)
        if risky(rec["name"]) and not self.confirmed:
            raise GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")
        self.acted = True
        if button == "left" and not double and self._try_semantic_click(rec):
            return
        rec, live = self._checked(i, need_rect=True)
        x0, y0, x1, y1 = live["rect"]
        self._front(self._top_of(rec))
        inputs.click_at((x0 + x1) // 2, (y0 + y1) // 2, button, 2 if double else 1)

    def dclick(self, id=None, **kw):
        self.click(id, double=True, **kw)

    def rclick(self, id=None, **kw):
        self.click(id, button="right", **kw)

    def set_value(self, id=None, value="", name=None, role=None):
        if not input_policy.is_normal():
            if self._bg_session() is None:
                input_policy.require_normal('legacy UIA value mutation')
            from .background_actions import _action
            with _action() as session:
                self._guard(SimpleNamespace(Name=_title(int(session.identity.target_hwnd))))
                rec, live = self._checked(self._id(id, name, role))
                if not rec.get("settable"):
                    raise ValueError(f"id {id} is not settable")
                with _bg_fg_guard(session.identity.target_hwnd):
                    self._ctl(rec).GetValuePattern().SetValue(value, waitTime=0)
                self._bg_focus_hint(session, live)
                return
        rec, _ = self._checked(self._id(id, name, role))
        if not rec.get("settable"):
            raise ValueError(f"id {id} is not settable")
        self.acted = True
        self._ctl(rec).GetValuePattern().SetValue(value, waitTime=0)

    def action(self, id=None, what="invoke", name=None, role=None):
        """Semantic action: invoke | toggle | select | expand | collapse | scroll_into_view | focus."""
        if not input_policy.is_normal():
            if self._bg_session() is None or what == "focus":
                input_policy.require_normal('legacy UIA action')
            from .background_actions import _action
            with _action() as session:
                self._guard(SimpleNamespace(Name=_title(int(session.identity.target_hwnd))))
                rec, live = self._checked(self._id(id, name, role))
                self._bg_mark(live, click=what in ("invoke", "toggle", "select", "expand", "collapse"))
                c = self._ctl(rec)
                get, meth = {"invoke": ("GetInvokePattern", "Invoke"), "toggle": ("GetTogglePattern", "Toggle"),
                             "select": ("GetSelectionItemPattern", "Select"),
                             "expand": ("GetExpandCollapsePattern", "Expand"),
                             "collapse": ("GetExpandCollapsePattern", "Collapse"),
                             "scroll_into_view": ("GetScrollItemPattern", "ScrollIntoView")}[what]
                p = getattr(c, get)()
                if not p:
                    raise ValueError(f"element does not support {what}")
                m = getattr(p, meth)
                with _bg_fg_guard(session.identity.target_hwnd):
                    return m() if what == "scroll_into_view" else m(waitTime=0)
        rec, _ = self._checked(self._id(id, name, role))
        c = self._ctl(rec)
        if what == "focus":
            self.acted = True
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
        self.acted = True
        return m() if what == "scroll_into_view" else m(waitTime=0)

    @staticmethod
    def _try_set_value(ctl, text, _sleep=time.sleep):
        """Call UIA SetValue and confirm Value changed (Chromium contenteditable ignores it silently)."""
        try:
            vp = ctl.GetValuePattern()
            if not vp:
                return False
            try:
                before = vp.Value
                has_val = True
            except AttributeError:
                before, has_val = None, False
            vp.SetValue(text, waitTime=0)
            if not has_val:
                return True
            before_s = before or ""
            if before_s == text:
                return True
            for dt in (0.0, 0.02, 0.04, 0.05, 0.05):
                if dt:
                    _sleep(dt)
                if (vp.Value or "") != before_s:
                    return True
            return False
        except Exception:
            return False

    def type(self, text, id=None, name=None, role=None, enter=False):
        """With a target: SetValue if it takes effect (instant, background) else focus/click + keys.
        Without: unicode keystrokes into the foreground target window.
        enter=True in a chat app (CHAT_APPS) needs confirm=True: Enter sends the message."""
        if not input_policy.is_normal():
            if id is None and name is None and role is None:
                from .background_actions import _action
                with _action() as session:
                    self._guard(SimpleNamespace(Name=_title(int(session.identity.target_hwnd))))
                    if enter:
                        self._chat_guard()
                    inputs.text(text)
                    if enter:
                        inputs.press('enter')
                return
            if self._bg_session() is None:
                input_policy.require_normal('legacy UIA typing')
            from .background_actions import _action
            with _action() as session:
                target_h = int(session.identity.target_hwnd)
                self._guard(SimpleNamespace(Name=_title(target_h)))
                if enter:
                    self._chat_guard()
                i = self._id(id, name, role)
                rec, live = self._checked(i)
                if rec.get("settable") and not _is_chromium_dom_field(rec):
                    with _bg_fg_guard(target_h):
                        changed = self._try_set_value(self._ctl(rec), text)
                    if changed:
                        self._bg_focus_hint(session, live)
                        if enter:
                            cx, cy = self._bg_target_point(target_h, i, rec, live)
                            inputs.click_at(cx, cy)
                            inputs.press('enter')
                        return
                cx, cy = self._bg_target_point(target_h, i, rec, live)
                inputs.click_at(cx, cy)
                inputs.text(text)
                if enter:
                    inputs.press('enter')
                return
        w, rec, live = None, None, None
        if id is not None or name is not None or role is not None:
            rec, live = self._checked(self._id(id, name, role))
            w = self._top_of(rec)
        if enter:
            self._chat_guard(w)  # before anything is typed or set
        self.acted = True
        if w is not None:
            ctl = self._ctl(rec)
            if rec.get("settable") and not _is_chromium_dom_field(rec) and self._try_set_value(ctl, text):
                if enter:
                    self._front(w)
                    inputs.press("enter")
                return
            self._front(w)
            try:
                ctl.SetFocus()
            except Exception:
                pass
            try:
                focused = bool(getattr(ctl, "HasKeyboardFocus", True))
            except Exception:
                focused = False
            if not focused:
                live_r = self._live(rec) if "el" in rec else None
                rect = live_r["rect"] if live_r and live_r["rect"][2] > live_r["rect"][0] else live["rect"]
                x0, y0, x1, y1 = rect
                if x1 > x0 and y1 > y0:
                    inputs.click_at((x0 + x1) // 2, (y0 + y1) // 2)
            inputs.text(text)
            if enter:
                inputs.press("enter")
            return
        self._front(w)
        inputs.text(text)
        if enter:
            inputs.press("enter")

    def key(self, spec, times=1):
        """Shortcut into the target window via scan codes: key('ctrl+s'), key('enter', times=3).
        Enter / ctrl+enter in a chat app (CHAT_APPS) needs confirm=True: it sends the message."""
        if not input_policy.is_normal():
            from .background_actions import _action
            with _action() as session:
                self._guard(SimpleNamespace(Name=_title(int(session.identity.target_hwnd))))
                if isinstance(spec, str) and spec.lower().split('+')[-1] in ('enter', 'return'):
                    self._chat_guard()
                return inputs.press(spec, times)
        input_policy.require_normal('legacy UIA key input')
        if isinstance(spec, str) and spec.lower().split("+")[-1] in ("enter", "return"):
            self._chat_guard()
        self.acted = True
        self._front()
        inputs.press(spec, times, hold=0.012, gap=0.012)

    def scroll(self, id=None, dir="down", n=3, name=None, role=None):
        if not input_policy.is_normal():
            if self._bg_session() is None:
                input_policy.require_normal('legacy UIA scrolling')
            from .background_actions import _action
            with _action() as session:
                if id is not None or name is not None or role is not None:
                    i = self._id(id, name, role)
                    rec, live = self._checked(i)
                    cx, cy = self._bg_target_point(int(session.identity.target_hwnd), i, rec, live)
                    inputs.move(cx, cy)
                inputs.wheel(n if dir == "up" else -n)
                return
        rec, live = self._checked(self._id(id, name, role))
        self.acted = True
        self._front(self._top_of(rec))
        x0, y0, x1, y1 = live["rect"]
        inputs.move((x0 + x1) // 2, (y0 + y1) // 2)
        inputs.wheel(n if dir == "up" else -n)

    def wait_for(self, name, role=None, timeout=5.0, gone=False):
        """Wait until a matching element appears (returns its id), or disappears when gone=True (returns True)."""
        end = time.monotonic() + timeout
        while True:
            self.stop()
            ids = self.find(role=role, name=name, raw=True, fresh=True)
            if gone and not ids:
                return True
            if not gone and ids:
                return ids[0]
            if time.monotonic() >= end:
                msg = f"{name!r} still present after {timeout}s" if gone else f"{name!r} not found in {timeout}s"
                raise TimeoutError(msg)
            time.sleep(0.1)

    def _resolve_background_target(self, target):
        if isinstance(target, str) and target.isascii() and target.isdecimal():
            target = int(target)
        if input_policy.is_normal():
            try:
                return self.resolve(target)
            except LookupError:
                if not isinstance(target, str) or not target:
                    raise
                t = target.lower()
                for h in self._hwnds():
                    ex = _exe(_pid(h)).lower()
                    if ex not in SHELL_HOSTS and t in ex:
                        w = self._ctrl(h)
                        if w and self._usable(w):
                            return w
                raise
        if isinstance(target, int):
            w = self._ctrl(target)
            if not w:
                if getattr(self, "reg", None) and target in self.reg.rec:
                    raise LookupError(f"{target} is an element id, not a window hwnd; pass window hwnd or title")
                raise LookupError(f"no window with hwnd {target}")
            return w
        t = str(target).lower()
        if not t:
            raise LookupError("empty window target")
        hwnds = self._hwnds()
        for h in hwnds:
            nm = _title(h).strip()
            if nm and t in nm.lower() and _exe(_pid(h)).lower() not in SHELL_HOSTS:
                w = self._ctrl(h)
                if w and self._usable(w):
                    return w
        for h in hwnds:
            ex = _exe(_pid(h)).lower()
            if ex not in SHELL_HOSTS and t in ex:
                w = self._ctrl(h)
                if w and self._usable(w):
                    return w
        raise LookupError(f"no window matching {target!r}; see windows()")

    def background(self, target=None, cmd=None, title=None, timeout=15.0):
        """Pin and operate a window (or launch cmd) in background mode without stealing focus."""
        if cmd is not None:
            return self.app(cmd, title=title, timeout=timeout, background=True)
        if not input_policy.is_normal():
            self._ensure_bg_authorized('background target activation', recover_disarmed=True)
            if target is None:
                from . import background_mode
                return background_mode.input_status()
        elif target is None:
            target = self.target_hwnd() or None
        w = self._resolve_background_target(target)
        self._guard(w)
        h = int(w.NativeWindowHandle)
        user_fg = _fg()
        if user_fg and user_fg != h:
            _keep_behind_foreground(h, user_fg)
        from . import background_mode
        if input_policy.is_normal() or not background_mode._state['sessions']:
            background_mode.input_mode('background', targets=[h])
        else:
            background_mode.adopt_target(h)
        self.win = w
        return w.Name

    def focus(self, target=None, hwnd=None, title=None):
        """Bring a window to front and target it: focus(hwnd=...), focus(title=...) or positional."""
        if input_policy.is_normal():
            w = self.resolve(hwnd if hwnd is not None else title if title is not None else target)
            self.acted = True
            self._front(w)
            self.win = w
            return w.Name
        state = self._ensure_bg_authorized('background target focus')
        arg = hwnd if hwnd is not None else title if title is not None else target
        from . import background_mode
        if arg is None:
            if state is True:
                if self._alive(self.win):
                    return self.background(int(self.win.NativeWindowHandle))
                raise LookupError('no authorized background window yet; pass target or call app(cmd)')
            pinned = int(state.identity.target_hwnd)
            w = self._ctrl(pinned)
            if not w:
                raise LookupError(f"no window with hwnd {pinned}")
            self._guard(w)
            _keep_behind_foreground(pinned)
            self.win = w
            return w.Name
        sessions = background_mode._state['sessions']
        matched_h = None
        if isinstance(arg, int) or (isinstance(arg, str) and arg.isascii() and arg.isdecimal()):
            cand = str(int(arg))
            if cand in sessions:
                matched_h = int(cand)
        else:
            t = str(arg).lower()
            for sh in sessions:
                ih = int(sh)
                if t and (t in _title(ih).lower() or t in _exe(_pid(ih)).lower()):
                    matched_h = ih
                    break
        if matched_h is not None:
            w = self._ctrl(matched_h)
            if not w:
                raise LookupError(f"no window with hwnd {matched_h}")
            self._guard(w)
            background_mode.input_target(matched_h)
            _keep_behind_foreground(matched_h)
            self.win = w
            return w.Name
        return self.background(arg)

    def app(self, cmd, title=None, timeout=15.0, background=None):
        """Launch a program / path / URI (e.g. shell:AppsFolder\\<AUMID>) and target its window."""
        bg = (not input_policy.is_normal()) if background is None else bool(background)
        if not bg:
            input_policy.require_normal('legacy application launch')
            self.acted = True
        elif not input_policy.is_normal():
            self._ensure_bg_authorized('background application launch', recover_disarmed=True)
        user_fg = _fg() if bg else 0
        before = {h: _title(h) for h in self._hwnds()}
        arg = f'"{cmd}"' if os.path.exists(cmd) else cmd
        is_uri = bool(re.match(r"^[a-z][a-z0-9+.-]*:(?![\\/])", cmd, re.I))
        if bg and not is_uri:
            arg = _background_launch_cmd(arg)
        hook_ctx = _bg_launch_hooks(set(before), user_fg) if bg else nullcontext(lambda: None)
        with hook_ctx as pump:
            if is_uri:
                if bg:
                    try:
                        os.startfile(cmd, show_cmd=SW_SHOWNOACTIVATE)  # URI / shell: activation outside process tree
                    except TypeError:
                        os.startfile(cmd)
                else:
                    os.startfile(cmd)  # URI / shell: activation runs outside our process tree
            elif bg:
                if self._spawn is Desk._ORIG_SPAWN:
                    self._spawn_background(arg)
                else:
                    self._spawn(arg)
            else:
                self._spawn(arg)
            expected_exe = None if is_uri else _cmd_exe_name(cmd)
            allow_terminal = expected_exe in _TERMINAL_EXES
            t, end, polls = title.lower() if title else None, time.time() + timeout, 0
            while time.time() < end:
                self.stop()
                pump()
                time.sleep(0.01 if bg else 0.1)
                pump()
                polls += 1
                hwnds = self._hwnds()
                new_cands = [
                    h for h in hwnds if h not in before and (nm := _title(h).strip())
                    and (ex := _exe(_pid(h)).lower()) not in SHELL_HOSTS
                    and (allow_terminal or ex not in _TERMINAL_EXES)
                    and (not t or t in nm.lower())
                ]
                if expected_exe:
                    matched = [h for h in new_cands if _exe_matches(_exe(_pid(h)), expected_exe)]
                    cands = matched if matched else (new_cands if polls >= 2 else [])
                else:
                    cands = new_cands
                if not cands and not (bg and not is_uri and "--new-window" in arg.lower()):
                    cands = [
                        h for h in hwnds
                        if h in before and (nm := _title(h)) != before[h] and nm.strip()
                        and (ex := _exe(_pid(h)).lower()) not in SHELL_HOSTS
                        and (allow_terminal or ex not in _TERMINAL_EXES)
                        and (
                            (expected_exe and _exe_matches(ex, expected_exe))
                            or (not expected_exe and t and t in nm.lower())
                        )
                    ]
                for h in cands:
                    w = self._ctrl(h)
                    if w and self._usable(w):
                        self._guard(w)
                        if bg:
                            _restore_bg_zorder(h, user_fg)
                            if h in _launch_cloaked:
                                _launch_cloaked.discard(h)
                                _set_cloak(h, False)
                                _restore_bg_zorder(h, user_fg)
                            from . import background_mode
                            if input_policy.is_normal() or not background_mode._state['sessions']:
                                background_mode.input_mode('background', targets=[h])
                            else:
                                background_mode.adopt_target(h)
                            if _class(h).startswith("Chrome_WidgetWin"):
                                _wake_occluded_chromium(h)
                            self.win = w
                            self.before = set(hwnds)
                            return w.Name
                        note = ""
                        try:
                            self._front(w)
                        except Exception as e:  # keep going (the window exists) but say it is not in front
                            note = f" (not brought to front: {e})"
                        self.win = w
                        self.before = set(hwnds)
                        return w.Name + note
        raise TimeoutError(f"no new window after launching {cmd!r}")

    def wait_window(self, title=None, exe=None, timeout=30.0):
        """Block until a top-level window matching title substring and/or exe name exists, then target it."""
        bg = not input_policy.is_normal()
        if bg:
            self._ensure_bg_authorized('legacy window adoption')
        user_fg = _fg() if bg else 0
        t, e, end = (title or "").lower(), (exe or "").lower(), time.time() + timeout
        while time.time() < end:
            self.stop()
            for h in self._hwnds():
                nm = _title(h)
                if nm.strip() and t in nm.lower():
                    ex = _exe(_pid(h)).lower()
                    if ex not in SHELL_HOSTS and (not e or ex == e):
                        w = self._ctrl(h)
                        if w and self._usable(w):
                            self._guard(w)
                            if bg:
                                _restore_bg_zorder(h, user_fg)
                                from . import background_mode
                                if not background_mode._state['sessions']:
                                    background_mode.input_mode('background', targets=[h])
                                else:
                                    background_mode.adopt_target(h)
                            self.win = w
                            return w.Name
            time.sleep(0.15)
        raise TimeoutError(f"no window title~{title!r} exe={exe!r} after {timeout}s")

    @staticmethod
    def _spawn(cmd):
        """Launch outside our process tree: MCP clients put the server in a kill-on-close job, so
        a plain child app would die (unsaved work included) when the session ends. Never inherit
        our stdio either: under MCP stdio it would corrupt/hold the protocol pipe."""
        input_policy.require_normal('legacy application launch')
        cmd = _resolve_launch_cmd(cmd)
        try:  # WMI (WmiPrvSE) creates it in this session, outside any job we are in (nested
            # jobs make CREATE_BREAKAWAY_FROM_JOB silently keep the child in the inner job)
            import win32com.client
            wmi = win32com.client.GetObject("winmgmts:")
            inp = wmi.Get("Win32_Process").Methods_("Create").InParameters.SpawnInstance_()
            inp.CommandLine = cmd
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

    @staticmethod
    def _spawn_background(cmd):
        """Launch outside our process tree without activating or stealing foreground."""
        if input_policy._mode == 'disarmed':
            raise input_policy.BackgroundBlockedError('background application launch blocked while input policy is disarmed')
        cmd = _resolve_launch_cmd(cmd)
        try:
            import win32com.client
            wmi = win32com.client.GetObject("winmgmts:")
            startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
            startup.ShowWindow = SW_SHOWNOACTIVATE
            inp = wmi.Get("Win32_Process").Methods_("Create").InParameters.SpawnInstance_()
            inp.CommandLine = cmd
            inp.ProcessStartupInformation = startup
            if wmi.ExecMethod("Win32_Process", "Create", inp).ReturnValue == 0:
                return
        except Exception:
            pass
        io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = SW_SHOWNOACTIVATE
        try:
            subprocess.Popen(cmd, shell=True, startupinfo=si, **io,
                             creationflags=subprocess.DETACHED_PROCESS
                             | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError:
            subprocess.Popen(cmd, shell=True, startupinfo=si, **io, creationflags=subprocess.DETACHED_PROCESS)

    def sh(self, cmd, timeout=30):
        input_policy.require_normal('legacy shell launch')
        if not self.confirmed:
            raise GuardBlocked("sh() runs shell commands: ask the user, then run(..., confirm=True)")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()[:2000]


Desk._ORIG_SPAWN = Desk._spawn

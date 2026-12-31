"""UI Automation: Codex-style window trees (pure formatting logic + live desktop helpers).

One BuildUpdatedCache call fetches the whole window subtree (TreeScope=Subtree, filtered to
the control view and on-screen elements); pure functions prune, collapse and render it.
Element ids are bound to the latest snapshot of their window: acting on an id re-reads the
live element and fails closed (StaleTarget) if it vanished or changed.
"""
import atexit, collections, contextlib, ctypes, ctypes.wintypes, difflib, json, logging, os, pathlib, re, shutil, subprocess, sys, threading, time, unicodedata, weakref
try:
    import winreg
except ImportError:
    winreg = None

from . import inputs, watchdog

logging.getLogger("comtypes").setLevel(logging.WARNING)

MAX_NAME = 60
SHOW_LINES = int(os.environ.get("WINHANDS_SHOW_LINES", "180"))
FIND_LINES = 100  # lines find() prints
OPEN_WAIT = 3.0   # s an action waits for a name= that the action before it may still be opening
ACTED_LATELY = 5.0  # s after an action in which its effect may still be on the way
EXACT_WAIT = 0.6  # s to let the exact name show up before taking one that differs in accents
BLANK_WAIT = 1.5  # s a page may stay blank while it is drawn again
SHOW_UP = 1.0     # s after an action before "it is not there" can mean "it is gone" (a spinner takes a moment)
INTERACTIVE = {"button", "check box", "combo box", "edit", "hyperlink", "list item", "menu item",
               "radio button", "slider", "spinner", "tab item", "tree item", "data item",
               "split button", "document", "header item"}
ROW_CONTROLS = {"button", "check box", "combo box", "edit", "hyperlink", "menu item", "radio button", "slider",
                "spinner", "split button"}  # what can be used inside a list or table row
DROP = {"scroll bar", "thumb", "separator", "tool tip"}
CANVAS_ROLES = {"pane", "custom", "image", "document", "group"}
CONTAINERS = {"pane", "tool bar", "tab", "group", "custom", "menu bar", "status bar", "title bar",
              "list", "tree", "table", "header", "window"}
ROLE_NAMES = frozenset(r.replace(" ", "") for r in INTERACTIVE | DROP | CANVAS_ROLES | CONTAINERS | {
    "text", "menu", "tab", "data grid", "progress bar", "calendar", "app bar", "header", "semantic zoom",
    "textbox", "input", "textfield", "field", "link", "radio", "dropdown", "select", "statictext", "tab list", "switch", "row", "cell", "heading", "option", "dialog"})
SHELL_HOSTS = {"shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe"}  # toasts, flyouts
RISKY = re.compile(r"\b(enviar|send|comprar|buy|pagar|pay|purchase|checkout|eliminar|delete|remove|"
                   r"instalar|install|permitir|allow|transferir|transfer|place order|suscribir|subscribe|"
                   r"publicar|publish)\b", re.I)
# closing a notice does nothing, whatever it reports ("Close notification Publish successful"). Only a bare notice or one
# that ends in a known result: any other text could be one more thing that the button does.
DISMISS = re.compile(r"\s*(cerrar|close|dismiss|descartar)\s+(la\s+|el\s+|the\s+)?(notificaci[oó]n|notification|aviso|toast)"
                     r"(\s+\w+(\s+\w+)?\s+(successful|successfully|completed|failed|exitos[oa]|correctamente|completad[oa]))?"
                     r"\s*", re.I)
NON_RISKY_CLICK_ROLES = frozenset({"edit", "document", "text", "spinner", "slider", "combo box",
                                   "pane", "group", "window", "tab item", "tree item"})
_PATTERN_IDS = {
    "GetInvokePattern": 10000, "GetSelectionPattern": 10001, "GetValuePattern": 10002,
    "GetScrollPattern": 10004, "GetExpandCollapsePattern": 10005, "GetSelectionItemPattern": 10010,
    "GetTextPattern": 10014, "GetTogglePattern": 10015, "GetScrollItemPattern": 10017, "GetLegacyIAccessiblePattern": 10018,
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


class DialogIgnored(RuntimeError):
    """A file dialog did not react to its accept button."""


class FocusFailed(RuntimeError):
    """The keyboard cursor could not be put in the target field: no key was sent."""


# ---------- pure logic (unit tested) ----------

UIA_VALUE_CAP = 450  # Chromium cuts ValuePattern.Value at 500 characters: longer texts can only be checked in part


def _squash(t):
    """Text without spaces, line ends or invisible marks: editors expose those differently from what was typed."""
    return re.sub(r"[\s\u200b\ufeff\ufffc]+", "", t)


def shows_part_of(shown, full):
    """Is what a field shows a view of `full`? Code editors expose only some lines, and with everything selected the
    first and the last ones joined by an ellipsis: every piece must be there, in order."""
    text, at = _squash(full), 0
    for piece in _squash(shown).split("\u2026"):
        i = text.find(piece, at)
        if i < 0:
            return False
        at = i + len(piece)
    return True


def field_holds(got, want):
    """Does a field showing `got` hold the text we wrote? True / False / None (cannot tell).
    A page may add separators of its own (1234567 -> 1.234.567) but never lose or keep other characters.
    Long or multi-line texts are only partly exposed by code editors."""
    g, w = _squash(got), _squash(want)
    if g == w:
        return True
    if "\n" in want or len(want) >= UIA_VALUE_CAP:
        return (g in w or shows_part_of(got, want)) if g else None
    if not w or not g:
        return False
    rest, extra = iter(g), []
    for ch in w:
        for x in rest:
            if x == ch:
                break
            extra.append(x)
        else:
            return False
    if not any(x.isalnum() for x in [*extra, *rest]):
        return True
    if re.fullmatch(r"-?\d+", w):  # a money or decimal field: 1000 -> $1,000.00
        return re.sub(r"[^\d-]", "", re.sub(r"[.,]0{1,2}(?=\D*$)", "", g)) == w
    return False


def _bare_url(t):
    return re.sub(r"^https?://", "", _squash(t), flags=re.I).rstrip("/").casefold()


def completed(got, want, before):
    """Did the page complete what was typed (face -> facebook.com)? Not when the rest is what the field held before:
    that is old text that was never deleted."""
    g, w, old = _squash(got).casefold(), _squash(want).casefold(), _squash(before or "").casefold()
    rest = g[len(w):]
    return bool(before is not None and rest and g.startswith(w) and any(c.isalpha() for c in w) and rest not in old)


def reformatted(got, want, before):
    """Did the page keep what was written in its own way: another letter case (abc -> ABC), or the mask or default of an
    emptied field ($0.00, __/__/____)? Not when the field still shows what it held before."""
    g, w = _squash(got), _squash(want)
    if not w:
        return not any(c.isalnum() and c != "0" for c in g)
    return g.casefold() == w.casefold() and before is not None and g != _squash(before)


def role_name(control_type_name):
    """'MenuItemControl' -> 'menu item'."""
    return re.sub(r"(?<!^)(?=[A-Z])", " ", control_type_name.replace("Control", "")).lower()


def risky(name):
    return bool(name) and bool(RISKY.search(name)) and not DISMISS.fullmatch(name)


def presses_enter(spec):
    """Is the last key of this shortcut Enter? "ctrl + enter" too."""
    key = spec.lower().split("+")[-1] if isinstance(spec, str) else ""
    return key in ("\r", "\n") or key.strip() in ("enter", "return")


# programs that run what comes after their name: app() asks first, as sh() does
SHELLS = frozenset({"cmd", "powershell", "powershell_ise", "pwsh", "bash", "sh", "wsl", "wt", "conhost", "wscript", "cscript",
                    "mshta", "rundll32", "regsvr32"})


def split_program(cmd):
    """Program and arguments of a command line: '"C:/a b/x.exe" -y' -> ("C:/a b/x.exe", "-y"). Without quotes, a path
    with spaces ends where Windows ends it: at the first part of the line that is a file."""
    m = re.match(r'\s*(?:"([^"]*)"|(\S+))\s*(.*)', cmd, re.S)
    if not m:
        return "", ""
    if m[2] and re.search(r"[\\/]", m[2]):
        line = cmd.strip()
        for gap in re.finditer(r"\s+|$", line):
            path = line[:gap.start()]
            if os.path.isfile(path) or os.path.isfile(path + ".exe"):
                return path, line[gap.end():]
    return m[1] or m[2] or "", m[3].strip()


def runs_commands(cmd):
    """Does this command line hand something to run to a shell or a script host?"""
    exe, rest = split_program(cmd)
    return bool(rest) and re.sub(r"\.(exe|com)$", "", re.split(r"[\\/]", exe)[-1].lower()) in SHELLS


def is_gone(err):
    """UIA's "element not available": the window or element was closed. Windows words it as a failed event."""
    return type(err).__name__ == "COMError" and bool(err.args) and err.args[0] == -2147220991


def is_chat(exe, title):
    return bool(CHAT_APPS.search(f"{exe} {title}"))


def route_line(target, fg):
    """Receipt of where real input went: the target window vs the actual foreground window."""
    f = lambda i: f'"{_clip(i["title"])}" hwnd={i["hwnd"]} exe={i["exe"]}' if i else "none"
    same = target and fg and target["hwnd"] == fg["hwnd"]
    warn = "" if same else "  <- MISMATCH: keys go to the foreground window, not the target"
    return f"input: target {f(target)} | foreground {f(fg)}{warn}"


def cap_lines(text, n=60, more="observe() for all"):
    """Keep dumps short: first n lines + a count of the rest."""
    lines = text.splitlines()
    if len(lines) <= n:
        return text
    return "\n".join(lines[:n] + [f"... +{len(lines) - n} lines ({more})"])


def _clip(s, n=MAX_NAME):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n] + "…"


def _fold(s):
    """For comparing names typed by an agent: no accents, no case, any run of odd spaces as one."""
    s = unicodedata.normalize("NFKD", str(s))
    return " ".join("".join(c for c in s if unicodedata.category(c) not in ("Mn", "Cf")).casefold().split())


def loose_hits(nodes, name):
    """Nodes whose whole name is `name` but for accents, case or spaces ("Sí" must not find "Siguiente"), or the only
    name that starts with one copied from a line that was cut with an ellipsis."""
    q = _fold(name)
    same = [n for n in nodes if q and _fold(n["name"]) == q]
    if same or not q.endswith("...") or len(str(name).strip()) < MAX_NAME - 5:  # "Configurar…" is a whole label
        return same
    q = q[:-3].rstrip()
    cut = [n for n in nodes if _fold(n["name"]).startswith(q)]
    return cut if len({n["name"] for n in cut}) == 1 else []  # several: the error lists them


def is_loose(rec, name):
    """Was this record found only by loose_hits(), not by its real name?"""
    t = str(name or "").lower()
    text = " ".join([rec.get("name") or "", rec.get("value") or "", *(rec.get("extra") or [])]).lower()
    return bool(t) and t not in text and " ".join(t.split()) not in text


def is_exact(rec, name):
    """Is `name` the whole name or value of this record, not a part of it?"""
    q = " ".join(str(name).lower().split())
    return any(" ".join(str(rec.get(k) or "").lower().split()) == q for k in ("name", "value"))


def same_element(ids, name, rec, beside):
    """For "is it gone?": without the elements that only contain the name ("Publish all" for "Publish") and were there
    beside the one that has exactly this name (beside: a set, kept between calls)."""
    if name is None:
        return ids
    q = " ".join(str(name).lower().split())
    # by identity, which stays when its text changes, and by name, which stays when the page is drawn again
    who = {i: {(rec.get(i, {}).get("role"), rec.get(i, {}).get(k)) for k in ("rid", "name")} for i in ids}
    exact = {i for i in ids if " ".join(str(rec.get(i, {}).get("name") or "").lower().split()) == q}
    if exact:
        beside.update(*(who[i] for i in ids if i not in exact))
    return [i for i in ids if i in exact or not who[i] & beside]


def similar_nodes(nodes, name, top=3):
    """The nodes named most like `name`, for an error that says what is there instead."""
    q, by = _fold(name)[:200], {}
    for n in nodes:
        f = _fold(n["name"])[:200]
        if f and (n["role"] in INTERACTIVE or n["role"] == "text"):
            old = by.get(f)
            if old is None or (old["role"] == "text" and n["role"] != "text"):
                by[f] = n
    return [by[f] for f in difflib.get_close_matches(q, by, top, 0.6)] if q else []


def _is_text_leaf(n):
    return n["role"] == "text" and not n["children"]


def _prune_list(children, win_area):
    out = []
    for c in children:
        for k in prune(c, win_area):
            if out and _is_text_leaf(k) and _is_text_leaf(out[-1]) and len(out[-1]["name"]) < 180:
                out[-1].setdefault("el_name", out[-1]["name"])  # what its element is really called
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
    """Fold list/grid item cells into the item line; cap long lists with a summary. The controls of a row stay in
    its "inner" and the items past the cap in the list's "overflow", so find() and clicks still reach them."""
    kids = [collapse_lists(c, max_items) for c in node["children"]]
    items = [c for c in kids if c["role"] in ("list item", "data item")]
    for it in items:
        extra, inner = [], []
        for d in flatten(it)[1:]:
            t = d["value"] or d["name"]
            if t and t != it["name"] and t not in extra:
                extra.append(t)
            if d["role"] in ROW_CONTROLS and (d["role"] != "edit" or d.get("settable")):
                inner.append(d)
            inner.extend(d.get("inner", ()))
        it["extra"], it["children"] = extra, []
        if inner:
            it["inner"] = [{**d, "children": []} for d in inner]
    capped = items or [c for c in kids if c["role"] == "tree item"]
    node = {**node, "children": kids}
    if len(capped) > max_items:
        drop = {id(c) for c in capped[max_items:]}
        node["children"] = [c for c in kids if id(c) not in drop]
        node["more"] = (max_items, len(capped))
        node["overflow"] = capped[max_items:]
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


def _active_nodes(flat):
    """The nodes of a window without the documents of its inactive tabs."""
    docs = _top_docs(flat[0]) if flat else []
    if len(docs) < 2:
        return list(flat)
    active = _active_doc(flat[0])
    out = {id(n) for d in docs if d is not active for n in flatten(d)}
    return [n for n in flat if id(n) not in out]


def _subdoc_blank(doc):
    """True when a nested OOPIF document has no populated AX tree (empty or a single childless canvas pane)."""
    kids = doc["children"]
    if not kids:
        return True
    return len(kids) == 1 and bool(kids[0].get("canvas"))


def _needs_wake(tree):
    """True when a covered Chromium window's active tab — or a large nested OOPIF document inside it (e.g.
    Power Apps Studio's authoring iframe) — hasn't populated its AX document tree yet."""
    active = _active_doc(tree)
    if active is not None:
        if not active["children"]:
            return True
        for n in flatten(active)[1:]:
            if n["role"] == "document":
                x0, y0, x1, y1 = n["rect"]
                if (x1 - x0) >= 200 and (y1 - y0) >= 150 and _subdoc_blank(n):
                    return True
        return False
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


def all_nodes(node, off=False):
    """flatten() plus what the printed tree leaves out: the controls of each row and the items past the list cap
    (marked "offlist": reachable, but not part of what observe() shows or compares)."""
    if off:
        node["offlist"] = True
    out = [node]
    for c in node.get("inner", ()):
        out += all_nodes(c, off)
    for c in node["children"]:
        out += all_nodes(c, off)
    for c in node.get("overflow", ()):
        out += all_nodes(c, True)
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
        for old_i in prev:
            if old_i not in cur:
                old_rec = self.rec.get(old_i)
                if old_rec is not None:
                    old_rec.pop("el", None)
                    old_rec["children"] = ()

    def drop(self, hwnd):
        """Evict all cached records, keys, and COM references belonging to a closed window/tab."""
        self.current.pop(hwnd, None)
        self.snap.pop(hwnd, None)
        dead_ids = [i for i, r in self.rec.items() if r.get("hwnd") == hwnd]
        if not dead_ids:
            return
        dead_set = set(dead_ids)
        for i in dead_ids:
            r = self.rec.pop(i, None)
            if r is not None:
                r.pop("el", None)
                r["children"] = ()
            k = self.key_of.pop(i, None)
            if k is not None and self.ids.get(k) == i:
                self.ids.pop(k, None)
        for k in [k for k, i in self.ids.items() if i in dead_set]:
            self.ids.pop(k, None)

    def _new(self):
        self._next += 1
        return self._next - 1

    def lines(self, flat):
        return {self.id_of(n): node_line(self.id_of(n), n) for n in flat}


def render(node, reg, depth=0):
    inner = node.get("inner", ())
    if inner:
        names = {c["value"] or c["name"] for c in inner}
        line = node_line(reg.id_of(node), {**node, "extra": [e for e in node.get("extra", ()) if e not in names]})
        line += " {" + "; ".join(node_line(reg.id_of(c), c) for c in inner[:6])
        line += (f"; +{len(inner) - 6} more, use find()" if len(inner) > 6 else "") + "}"
    else:
        line = node_line(reg.id_of(node), node)
    lines = ["  " * depth + line]
    for c in node["children"]:
        lines.append(render(c, reg, depth + 1))
    if node.get("more"):
        shown, total = node["more"]
        lines.append("  " * (depth + 1) + f"(showing 1-{shown} of {total}; use find())")
    return "\n".join(lines)


def diff(before, after, cap=80):
    """What is new or changed first; then what went away, shortened when it does not fit."""
    out = []
    for i, line in after.items():
        if i not in before:
            out.append(f"+ {line}")
        elif before[i] != line:
            out.append(f"~ {line}")
    if len(out) > cap:
        out = out[:cap] + [f"... +{len(out) - cap} more changes"]
    gone = [f"- {line}" for i, line in before.items() if i not in after]
    if len(gone) > max(12, cap - len(out)):
        gone = gone[:8] + [f"- ... and {len(gone) - 8} more gone"]
    out += gone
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


def stale_reason(rec, live, need_rect=False, check_name=True):
    if live is None:
        return "element gone"
    if live["role"] != rec["role"]:
        return f"role changed ({rec['role']} -> {live['role']})"
    was = rec.get("el_name", rec["name"])  # a merged text line keeps the name of its first element
    if check_name and live["name"] != was:
        return f"name changed ({was!r} -> {live['name']!r})"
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

P_RID, P_RECT, P_TYPE, P_NAME, P_FOCUS, P_ENABLED = 30000, 30001, 30003, 30005, 30008, 30010
P_INVOKE, P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TOGGLE_OK, P_VALUE_OK, P_LEGACY_OK = 30031, 30028, 30034, 30036, 30041, 30043, 30090
P_VALUE, P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE = 30045, 30046, 30070, 30079, 30086
_W = ctypes.wintypes
_ENUM_PROC = ctypes.WINFUNCTYPE(ctypes.c_bool, _W.HWND, _W.LPARAM)


class _WP(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                ("ptMin", _W.POINT), ("ptMax", _W.POINT), ("rcNorm", _W.RECT)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", _W.DWORD), ("rcMonitor", _W.RECT), ("rcWork", _W.RECT), ("dwFlags", _W.DWORD)]


# Private WinDLL instances with explicit 64-bit-safe signatures (never clash with ctypes.windll / uiautomation,
# and work cleanly in standalone processes like watchdog.py without importing uiautomation).
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_mu = ctypes.WinDLL("user32", use_last_error=True)
_mk = ctypes.WinDLL("kernel32", use_last_error=True)
_dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
for _f, _a, _r in (
    (_u32.EnumWindows, (_ENUM_PROC, _W.LPARAM), _W.BOOL),
    (_u32.EnumChildWindows, (_W.HWND, _ENUM_PROC, _W.LPARAM), _W.BOOL),
    (_u32.FindWindowExW, (_W.HWND, _W.HWND, _W.LPCWSTR, _W.LPCWSTR), _W.HWND),
    (_u32.GetDlgCtrlID, (_W.HWND,), ctypes.c_int),
    (_u32.IsWindow, (_W.HWND,), _W.BOOL),
    (_u32.IsWindowVisible, (_W.HWND,), _W.BOOL),
    (_u32.IsWindowEnabled, (_W.HWND,), _W.BOOL),
    (_u32.IsIconic, (_W.HWND,), _W.BOOL),
    (_u32.IsZoomed, (_W.HWND,), _W.BOOL),
    (_u32.GetWindowTextW, (_W.HWND, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.GetClassNameW, (_W.HWND, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_u32.GetWindowThreadProcessId, (_W.HWND, ctypes.POINTER(_W.DWORD)), _W.DWORD),
    (_u32.GetWindow, (_W.HWND, _W.UINT), _W.HWND),
    (_u32.GetAncestor, (_W.HWND, _W.UINT), _W.HWND),
    (_u32.GetDesktopWindow, (), _W.HWND),
    (_u32.GetForegroundWindow, (), _W.HWND),
    (_u32.SetForegroundWindow, (_W.HWND,), _W.BOOL),
    (_u32.GetWindowRect, (_W.HWND, ctypes.POINTER(_W.RECT)), _W.BOOL),
    (_u32.GetWindowPlacement, (_W.HWND, ctypes.POINTER(_WP)), _W.BOOL),
    (_u32.SetWindowPlacement, (_W.HWND, ctypes.POINTER(_WP)), _W.BOOL),
    (_u32.SetWindowPos, (_W.HWND, _W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, _W.UINT), _W.BOOL),
    (_u32.ShowWindow, (_W.HWND, ctypes.c_int), _W.BOOL),
    (_u32.GetWindowLongW, (_W.HWND, ctypes.c_int), _W.LONG),
    (_u32.SetWindowLongW, (_W.HWND, ctypes.c_int, _W.LONG), _W.LONG),
    (_u32.SetLayeredWindowAttributes, (_W.HWND, _W.COLORREF, ctypes.c_ubyte, _W.DWORD), _W.BOOL),
    (_u32.GetLayeredWindowAttributes,
     (_W.HWND, ctypes.POINTER(_W.COLORREF), ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(_W.DWORD)), _W.BOOL),
    (_u32.RedrawWindow, (_W.HWND, ctypes.POINTER(_W.RECT), _W.HRGN, _W.UINT), _W.BOOL),
    (_u32.GetWindowRgnBox, (_W.HWND, ctypes.POINTER(_W.RECT)), ctypes.c_int),
    (_u32.MonitorFromWindow, (_W.HWND, _W.DWORD), _W.HMONITOR),
    (_u32.MonitorFromRect, (ctypes.POINTER(_W.RECT), _W.DWORD), _W.HMONITOR),
    (_u32.GetMonitorInfoW, (_W.HMONITOR, ctypes.POINTER(_MONITORINFO)), _W.BOOL),
    (_u32.GetSystemMetrics, (ctypes.c_int,), ctypes.c_int),
    (_u32.GetCursorPos, (ctypes.POINTER(_W.POINT),), _W.BOOL),
    (_u32.WindowFromPoint, (_W.POINT,), _W.HWND),
    (_u32.ScreenToClient, (_W.HWND, ctypes.POINTER(_W.POINT)), _W.BOOL),
    (_u32.GetAsyncKeyState, (ctypes.c_int,), ctypes.c_short),
    (_u32.PostMessageW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), _W.BOOL),
    (_u32.SendMessageTimeoutW,
     (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM, _W.UINT, _W.UINT, ctypes.POINTER(ctypes.c_size_t)), _W.LPARAM),
    (_u32.GetDlgItem, (_W.HWND, ctypes.c_int), _W.HWND),
    (_u32.AttachThreadInput, (_W.DWORD, _W.DWORD, _W.BOOL), _W.BOOL),
    (_u32.RegisterHotKey, (_W.HWND, ctypes.c_int, _W.UINT, _W.UINT), _W.BOOL),
    (_u32.UnregisterHotKey, (_W.HWND, ctypes.c_int), _W.BOOL),
    (_u32.PeekMessageW, (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT, _W.UINT), _W.BOOL),
    (_u32.GetMessageW, (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT), ctypes.c_int),
    (_u32.TranslateMessage, (ctypes.POINTER(_W.MSG),), _W.BOOL),
    (_u32.DispatchMessageW, (ctypes.POINTER(_W.MSG),), _W.LPARAM),
    (_u32.MsgWaitForMultipleObjects, (_W.DWORD, ctypes.c_void_p, _W.BOOL, _W.DWORD, _W.DWORD), _W.DWORD),
    (_mu.GetMenu, (_W.HWND,), _W.HMENU), (_mu.GetSubMenu, (_W.HMENU, ctypes.c_int), _W.HMENU),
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
    (_mu.GetClipboardOwner, (), _W.HWND), (_mu.CountClipboardFormats, (), ctypes.c_int),
    (_mu.GetOpenClipboardWindow, (), _W.HWND),
    (_mu.RegisterClipboardFormatW, (_W.LPCWSTR,), _W.UINT),
    (_mu.DefWindowProcW, (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM), ctypes.c_ssize_t),
    (_mu.UnregisterClassW, (_W.LPCWSTR, _W.HINSTANCE), _W.BOOL),
    (_mu.GetClassNameW, (_W.HWND, _W.LPWSTR, ctypes.c_int), ctypes.c_int),
    (_mu.NotifyWinEvent, (_W.DWORD, _W.HWND, ctypes.c_long, ctypes.c_long), None),
    (_mu.SetTimer, (_W.HWND, ctypes.c_size_t, _W.UINT, ctypes.c_void_p), ctypes.c_size_t),
    (_mu.KillTimer, (_W.HWND, ctypes.c_size_t), _W.BOOL),
    (_mu.GetMessageW, (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT), ctypes.c_int),
    (_mu.TranslateMessage, (ctypes.POINTER(_W.MSG),), _W.BOOL),
    (_mu.DispatchMessageW, (ctypes.POINTER(_W.MSG),), _W.LPARAM),
    (_mu.PostQuitMessage, (ctypes.c_int,), None),
    (_mk.GetModuleHandleW, (_W.LPCWSTR,), _W.HMODULE),
    (_mk.OpenProcess, (_W.DWORD, _W.BOOL, _W.DWORD), ctypes.c_void_p),
    (_mk.QueryFullProcessImageNameW, (ctypes.c_void_p, _W.DWORD, _W.LPWSTR, ctypes.POINTER(_W.DWORD)), _W.BOOL),
    (_mk.GetExitCodeProcess, (ctypes.c_void_p, ctypes.POINTER(_W.DWORD)), _W.BOOL),
    (_mk.GetCurrentThreadId, (), _W.DWORD),
    (_mk.GlobalAlloc, (_W.UINT, ctypes.c_size_t), ctypes.c_void_p),
    (_mk.GlobalSize, (ctypes.c_void_p,), ctypes.c_size_t),
    (_mk.GlobalLock, (ctypes.c_void_p,), ctypes.c_void_p),
    (_mk.GlobalUnlock, (ctypes.c_void_p,), _W.BOOL),
    (_mk.GlobalFree, (ctypes.c_void_p,), ctypes.c_void_p),
    (_mk.CreateMutexW, (ctypes.c_void_p, _W.BOOL, _W.LPCWSTR), ctypes.c_void_p),
    (_mk.WaitForSingleObject, (ctypes.c_void_p, _W.DWORD), _W.DWORD),
    (_mk.ReleaseMutex, (ctypes.c_void_p,), _W.BOOL),
    (_mk.CloseHandle, (ctypes.c_void_p,), _W.BOOL),
    (_dwm.DwmGetWindowAttribute, (_W.HWND, _W.DWORD, ctypes.c_void_p, _W.DWORD), ctypes.c_long),
    (_dwm.DwmSetWindowAttribute, (_W.HWND, _W.DWORD, ctypes.c_void_p, _W.DWORD), ctypes.c_long),
):
    _f.argtypes, _f.restype = _a, _r

_EXE_CACHE = {}       # pid -> (exe_name, monotonic_expiry)
_EXE_CACHE_TTL = 60.0


def _top_hwnds():
    """Visible top-level hwnds (Win32 EnumWindows, front to back)."""
    out = []

    @_ENUM_PROC
    def cb(h, _):
        if _u32.IsWindowVisible(h):
            out.append(h)
        return True
    _u32.EnumWindows(cb, 0)
    return out


_ATTRIBUTE = r"\[[^\[\]]*\]"
for _ in range(3):  # [OutputType([Collections.Generic.List[string]])]
    _ATTRIBUTE = rf"\[(?:[^\[\]]|{_ATTRIBUTE})*\]"
# A PowerShell script with a using or param block, after blanks, comments and attributes
_FIRST_STATEMENT = re.compile(rf"(?:\s|#[^\n]*\n|<#(?:(?!#>).)*#>|{_ATTRIBUTE})*(?:using|param)\b", re.I | re.S)


def _console_text(raw):
    """What a console program wrote: UTF-8, or the console's own code page when it does not follow the one asked for."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("oem", errors="replace")
    return text.replace("\r\n", "\n")


def _title(h):
    buf = ctypes.create_unicode_buffer(512)
    _u32.GetWindowTextW(h, buf, 512)
    return buf.value


def _class_name(h):
    buf = ctypes.create_unicode_buffer(64)
    _u32.GetClassNameW(h, buf, 64)
    return buf.value


def _pid(h):
    pid = _W.DWORD()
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


def _is_file_dialog(h):
    """Windows' own Open / Save dialog."""
    return _class_name(h) == "#32770" and bool(_u32.FindWindowExW(h, None, "DUIViewWndClassName", None))


def _dialog_state(h):
    """What a press may change in a dialog: open, blocked by a message of its own, and the texts it shows."""
    if not _u32.IsWindow(h) or not _u32.IsWindowVisible(h):
        return "closed"
    texts = []

    @_ENUM_PROC
    def each(c, _):
        buf = ctypes.create_unicode_buffer(300)
        inputs._u32.SendMessageTimeoutW(c, 0x000D, 300, ctypes.addressof(buf), 0x0002, 100, None)  # WM_GETTEXT
        texts.append((c, buf.value))
        return True
    _u32.EnumChildWindows(h, each, 0)
    return bool(_u32.IsWindowEnabled(h)), tuple(texts)


def _press_dialog_button(h, button, press, name, stop=lambda: None, wait=1.2):
    """Press a button of a file dialog. In a background dialog the accept button's click is sometimes lost: when
    nothing at all changed and the dialog is idle, send it once more the way Enter does; then raise."""
    if not button or _u32.GetDlgCtrlID(button) != 1:  # IDOK: Guardar / Abrir
        return press()
    was = _dialog_state(h)

    def reacted():
        end = time.monotonic() + wait
        while time.monotonic() < end:
            stop()
            if _dialog_state(h) != was:
                return True
            time.sleep(0.05)
        # still working on the click (a slow folder): not idle, so do not press again
        return not inputs._u32.SendMessageTimeoutW(h, 0, 0, 0, 0x0002, 3000, None) or _dialog_state(h) != was

    press()
    if reacted():
        return None
    inputs._u32.PostMessageW(h, 0x0111, 1, button)  # WM_COMMAND(IDOK)
    if not reacted():
        raise DialogIgnored(f"the file dialog is still open and unchanged after pressing {name!r} twice: check the file "
                            "name and folder with observe()")


def _dialog_of(h):
    """Frontmost dialog owned by h, if any."""
    return next((x for x in _top_hwnds() if x != h and _u32.GetWindow(x, 4) == h and _modal(x)), None)


def _exe(pid):
    if not pid:
        return "?"
    now = time.monotonic()
    cached = _EXE_CACHE.get(pid)
    if cached and now < cached[1]:
        return cached[0]
    h = _mk.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        _EXE_CACHE.pop(pid, None)
        return "?"
    try:
        buf, n = ctypes.create_unicode_buffer(1024), _W.DWORD(1024)
        ok = _mk.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
        name = os.path.basename(buf.value) if ok else "?"
        if name != "?":
            if len(_EXE_CACHE) > 256:
                for k in [k for k, (_, exp) in _EXE_CACHE.items() if now >= exp]:
                    _EXE_CACHE.pop(k, None)
            _EXE_CACHE[pid] = (name, now + _EXE_CACHE_TTL)
        return name
    finally:
        _mk.CloseHandle(h)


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
    getattr(_u32, "SetWindowPos", lambda *a: 0)(h, after, x, y, w, hp, flags)


_CLIP_STANDARD_HGLOBAL = frozenset({1, 7, 8, 13, 15, 16, 17})  # TEXT, OEMTEXT, DIB, UNICODETEXT, HDROP, LOCALE, DIBV5
_CLIP_SKIP_NAMES = frozenset({"DataObject", "Ole Private Data", "Embed Source", "Embedded Object",
                              "Link Source", "ObjectLink", "OwnerLink"})
_CLIP_MAX_FORMAT_BYTES = 256 * 1024 * 1024  # a screenshot of two 4K monitors is 66 MB, in two formats
_CLIP_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_CLIP_MUTEX_NAME = "Local\\winhands-clipboard"
PASTE_READ_TIMEOUT = 3.0  # s paste() waits for the app to read the clipboard before restoring the user's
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
def _clip_lock(timeout=20.0, stop=None, name=None):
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


class ClipboardTooBig(RuntimeError):
    pass


def _clip_save():
    """Snapshot all copyable HGLOBAL clipboard formats (text, DIB/DIBV5 screenshots, HDROP files, HTML,
    RTF, PNG, custom registered formats) so copy()/paste() never wipes non-text user clipboard content.
    Raises when something is too big to keep: using the clipboard would lose it."""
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
                    if sz > _CLIP_MAX_FORMAT_BYTES or total + sz > _CLIP_MAX_TOTAL_BYTES:
                        raise ClipboardTooBig(f"the user's clipboard holds {sz >> 20} MB, too much to keep and put back: "
                                              "nothing was done. Ask the user to copy something smaller, then try "
                                              "again")
                    if sz > 0:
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


def _clip_foreign(ours, h=0):
    """Does the clipboard hold something that winhands did not put there? `ours`: the texts it wrote or asked the page
    to copy. It means the user copied something in the meantime: that is what they expect to paste next. What the
    program of window h (the one winhands works in) wrote is a late answer to winhands, unless the user is in it."""
    for _ in range(5):
        if _PASTE_OFFER is not None and _PASTE_OFFER.hwnd and _mu.GetClipboardOwner() == _PASTE_OFFER.hwnd:
            return False
        if not _mu.CountClipboardFormats():
            return False  # empty: nothing of theirs to lose
        owner = _mu.GetClipboardOwner() if h else 0
        if owner and _pid(owner) == _pid(h) != _pid(_u32.GetForegroundWindow() or 0):
            return False
        text = _clip_get()
        if text is not None:
            return text not in ours
        if not _mu.IsClipboardFormatAvailable(13):
            return True   # an image, files...
        time.sleep(0.03)  # an app is writing it right now
    return True


def _clip_same_app(h):
    """Was the clipboard written by the program of window h? With the user in another window of that browser it can be
    their copy or a late answer of the page: only what the page answers next tells."""
    owner = _mu.GetClipboardOwner()
    return bool(owner and _pid(owner) == _pid(h))


def _clip_keep(prev, ours, h=0):
    """What to give back at the end: a newer copy of the user's when there is one, else `prev`."""
    if _clip_foreign(ours, h):
        try:
            new = _clip_save()
        except ClipboardTooBig:  # the user's copy stays where it is
            raise ClipboardTooBig("the user copied something too big to keep while winhands was using the clipboard, so it "
                                  "stopped half-way: check the field before trying again") from None
        return prev if new is None else new
    return prev


def _clip_give_back(prev, ours, h=0):
    """Put the user's clipboard back, unless they copied something else while winhands used it."""
    if not _clip_foreign(ours, h):
        _clip_restore(prev)


def _clip_by_user(h):
    """Was the clipboard just written by the program the user is in, and not by the one window h belongs to?"""
    owner, fg = _mu.GetClipboardOwner(), _u32.GetForegroundWindow()
    pid = _pid(owner) if owner else 0
    return bool(pid and fg and pid == _pid(fg) and pid != _pid(h))


_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, _W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM)


class _WNDCLASS(ctypes.Structure):
    _fields_ = [("style", _W.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", _W.HINSTANCE), ("hIcon", _W.HICON),
                ("hCursor", _W.HANDLE), ("hbrBackground", _W.HBRUSH), ("lpszMenuName", _W.LPCWSTR),
                ("lpszClassName", _W.LPCWSTR)]


_mu.RegisterClassW.argtypes, _mu.RegisterClassW.restype = (ctypes.POINTER(_WNDCLASS),), _W.ATOM
_mu.PeekMessageW.argtypes = (ctypes.POINTER(_W.MSG), _W.HWND, _W.UINT, _W.UINT, _W.UINT)
_mu.PeekMessageW.restype = _W.BOOL


class _OfferEvent(threading.Event):
    foreign_read = False


class _PasteOffer:
    """Clipboard owner (a message-only window on its own thread) that offers paste() text by delayed rendering:
    the clipboard holds only a promise of CF_UNICODETEXT, and the moment the target app really reads it Windows
    sends WM_RENDERFORMAT here. paste() restores the user's clipboard only after that read. A fixed sleep raced
    busy background pages: Power Apps Studio read the clipboard after the restore and pasted the user's previous
    clipboard instead of the formula."""

    def __init__(self):
        self.hwnd, self.data = 0, None
        self.target_pid = 0
        self.foreign_read = False
        self.read = _OfferEvent()
        self._proc = _WNDPROC(self._wndproc)  # kept alive for the window's whole life
        self._ready = threading.Event()
        threading.Thread(target=self._loop, daemon=True, name="winhands-clipboard").start()
        self._ready.wait(2)

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == 0x0305:                    # WM_RENDERFORMAT: the reader holds the clipboard open; just set it
            if wp == 13 and self.data is not None:
                _clip_put_bytes(13, self.data)
                tpid = getattr(self, "target_pid", 0)
                if tpid:
                    try:
                        reader = _mu.GetOpenClipboardWindow()
                        rpid = _pid(reader) if reader else 0
                        if rpid and rpid != tpid:
                            self.foreign_read = True
                            self.read.foreign_read = True
                    except Exception:
                        pass
                self.read.set()
            return 0
        if msg == 0x0306:                    # WM_RENDERALLFORMATS: our window is going away while still the owner
            if self.data is not None and _mu.OpenClipboard(hwnd):
                try:
                    if _mu.GetClipboardOwner() == hwnd:
                        _clip_put_bytes(13, self.data)
                finally:
                    _mu.CloseClipboard()
            return 0
        if msg == 0x0307:                    # WM_DESTROYCLIPBOARD: someone else took the clipboard
            self.data = None
            return 0
        return _mu.DefWindowProcW(hwnd, msg, wp, lp)

    def _loop(self):
        try:
            _mu.DefWindowProcW.argtypes = (_W.HWND, _W.UINT, _W.WPARAM, _W.LPARAM)
            _mu.DefWindowProcW.restype = ctypes.c_ssize_t
            _mu.RegisterClassW.argtypes, _mu.RegisterClassW.restype = (ctypes.POINTER(_WNDCLASS),), _W.ATOM
            _mk.GetModuleHandleW.argtypes, _mk.GetModuleHandleW.restype = (_W.LPCWSTR,), _W.HMODULE
            inst = _mk.GetModuleHandleW(None)
            name = f"winhands-paste-{os.getpid()}"
            wc = _WNDCLASS(lpfnWndProc=self._proc, hInstance=inst, lpszClassName=name)
            if _mu.RegisterClassW(ctypes.byref(wc)) or ctypes.get_last_error() == 1410:
                self.hwnd = _mu.CreateWindowExW(0, name, None, 0, 0, 0, 0, 0, _W.HWND(-3), None, inst, None) or 0
        finally:
            self._ready.set()                # HWND_MESSAGE parent above: never visible, never in Alt+Tab
        if not self.hwnd:
            return
        msg = ctypes.wintypes.MSG()
        while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _u32.TranslateMessage(ctypes.byref(msg))
            _u32.DispatchMessageW(ctypes.byref(msg))

    def offer(self, text, target_pid=0):
        """Promise text on the clipboard (kept out of Win+V history and Cloud Clipboard). Returns the Event that is
        set when an app reads it, or None when the clipboard could not be taken (caller falls back)."""
        if not self.hwnd:
            return None
        data = (str(text) + "\x00").encode("utf-16-le")
        self.target_pid = int(target_pid or 0)
        self.foreign_read = False
        self.read.foreign_read = False
        self.read.clear()
        for _ in range(6):
            if _mu.OpenClipboard(self.hwnd):
                break
            time.sleep(0.01)
        else:
            return None
        try:
            _mu.EmptyClipboard()             # makes our window the owner that receives WM_DESTROYCLIPBOARD
            self.foreign_read = False        # clear after EmptyClipboard: no late reader from a prior offer can race
            self.read.foreign_read = False
            self.read.clear()
            self.data = data                 # after EmptyClipboard: our own WM_DESTROYCLIPBOARD clears data
            _mu.SetClipboardData(13, None)   # delayed rendering of CF_UNICODETEXT
            for fmt, raw in _clip_history_formats():
                _clip_put_bytes(fmt, raw)
            ok = bool(_mu.IsClipboardFormatAvailable(13))
        finally:
            _mu.CloseClipboard()
        return self.read if ok else None


_PASTE_OFFER = None


def _clip_offer(text, target_pid=0):
    """Delayed-render text for paste() -> Event set once the target app reads it, or None (use a timed paste)."""
    global _PASTE_OFFER
    if _clip_set is not _CLIP_SET_ORIG:
        return None
    try:
        if _PASTE_OFFER is None:
            _PASTE_OFFER = _PasteOffer()
        return _PASTE_OFFER.offer(text, target_pid=target_pid)
    except Exception:
        return None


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

_OCC_WM_POKE = 0x0401
_OCC_WM_HIDE = 0x0402
_OCC_WM_STOP = 0x0403
_OCC_WM_CYCLE = 0x0404
_OCC_CLS_LOCK = threading.Lock()
_OCC_CLS_REGISTERED = False
_OCC_DEF_PROC = _WNDPROC(lambda h, m, w, l: _mu.DefWindowProcW(h, m, w, l))
_OCC_THUMB_CLASSES = frozenset({"TaskListThumbnailWnd", "MultitaskingViewFrame"})


def _mu_class_name(h):
    buf = ctypes.create_unicode_buffer(64)
    return buf.value if _mu.GetClassNameW(h, buf, 64) else ""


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
        self._wp = _WNDPROC(self._wndproc)
        self._hp = _WINEVENTPROC(self._on_hide)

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
                _mu.KillTimer(hwnd, 2)
                self._cycle_follow = 0
                _mu.NotifyWinEvent(0x8002, self._sentinel, 0, 0)  # EVENT_OBJECT_SHOW, OBJID_WINDOW
                if wp:
                    _mu.SetTimer(hwnd, 1, int(wp), None)
            return 0
        if msg == _OCC_WM_CYCLE:
            # Force a genuine OCCLUDED -> VISIBLE transition in Chromium even when showing_thumbnails_ is already true:
            # emit HIDE first, wait gap_ms (wp), then timer 1 emits SHOW and schedules follow-up timer 2 (lp).
            _mu.KillTimer(hwnd, 1)
            _mu.KillTimer(hwnd, 2)
            if hwnd == self._host and self._active and self._sentinel:
                self._cycle_follow = int(lp) if lp else 0
                _mu.NotifyWinEvent(0x8003, self._sentinel, 0, 0)
                _mu.SetTimer(hwnd, 1, max(16, int(wp) if wp else 45), None)
            return 0
        if msg == _OCC_WM_HIDE:
            _mu.KillTimer(hwnd, 1)
            _mu.KillTimer(hwnd, 2)
            if hwnd == self._host:
                self._cycle_follow = 0
            s = lp or (self._sentinel if hwnd == self._host else 0)
            if s and not self._active:
                _mu.NotifyWinEvent(0x8003, s, 0, 0)  # EVENT_OBJECT_HIDE, OBJID_WINDOW
            return 0
        if msg == _OCC_WM_STOP:
            _mu.KillTimer(hwnd, 1)
            _mu.KillTimer(hwnd, 2)
            if hwnd == self._host:
                self._cycle_follow = 0
            s = lp or (self._sentinel if hwnd == self._host else 0)
            if wp and s and not self._active:
                _mu.NotifyWinEvent(0x8003, s, 0, 0)
            _mu.PostQuitMessage(0)
            return 0
        if msg == 0x0113 and wp in (1, 2):  # WM_TIMER follow-up / cycle re-show
            _mu.KillTimer(hwnd, int(wp))
            if hwnd == self._host and self._active and self._sentinel:
                _mu.NotifyWinEvent(0x8002, self._sentinel, 0, 0)
                if wp == 1 and self._cycle_follow:
                    fl = self._cycle_follow
                    self._cycle_follow = 0
                    _mu.SetTimer(hwnd, 2, fl, None)
            return 0
        return _mu.DefWindowProcW(hwnd, msg, wp, lp)

    def _on_hide(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if not self._active or not hwnd or id_object != 0 or id_child != 0:
            return
        try:
            s, h = self._sentinel, self._host
            if _mu_class_name(hwnd) in _OCC_THUMB_CLASSES and s and h:
                # Explorer hid its taskbar/Alt+Tab preview (or a peer session finished): immediately re-show
                # and schedule one 50ms follow-up in case our SHOW raced ahead of the HIDE in Chromium.
                _mu.NotifyWinEvent(0x8002, s, 0, 0)
                _mu.SetTimer(h, 1, 50, None)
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
            inst = _mk.GetModuleHandleW(None)
            msg = ctypes.wintypes.MSG()
            _mu.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # ensure thread message queue exists before publishing tid
            tid = _mk.GetCurrentThreadId()
            with _OCC_CLS_LOCK:
                if not _OCC_CLS_REGISTERED:
                    wc_thumb = _WNDCLASS(lpfnWndProc=_OCC_DEF_PROC, hInstance=inst, lpszClassName="TaskListThumbnailWnd")
                    atom = _mu.RegisterClassW(ctypes.byref(wc_thumb))
                    if atom or ctypes.get_last_error() == 1410:  # ERROR_CLASS_ALREADY_EXISTS
                        _OCC_CLS_REGISTERED = True
            wc_host = _WNDCLASS(lpfnWndProc=self._wp, hInstance=inst, lpszClassName=host_cls)
            if _OCC_CLS_REGISTERED and (_mu.RegisterClassW(ctypes.byref(wc_host)) or ctypes.get_last_error() == 1410):
                host_reg = True
                host = _mu.CreateWindowExW(
                    0, host_cls, None, 0, 0, 0, 0, 0, _W.HWND(-3), None, inst, None
                ) or 0
                if host:
                    sentinel = _mu.CreateWindowExW(
                        0, "TaskListThumbnailWnd", None, 0x40000000, 0, 0, 0, 0, host, None, inst, None
                    ) or 0
                if sentinel:
                    # WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS (0x0002): never fires on our own HIDE
                    hook = _mu.SetWinEventHook(0x8003, 0x8003, None, self._hp, 0, 0, 0x0002) or 0
                    with self._lock:
                        if self._gen == gen:
                            self._host, self._sentinel, self._tid = host, sentinel, tid
                            published = True
        except Exception:
            if hook:
                _mu.UnhookWinEvent(hook)
                hook = 0
            if sentinel:
                _mu.DestroyWindow(sentinel)
                sentinel = 0
            if host:
                _mu.DestroyWindow(host)
                host = 0
        finally:
            ready.set()
        if not sentinel or not published:
            if hook:
                _mu.UnhookWinEvent(hook)
            if sentinel:
                _mu.DestroyWindow(sentinel)
            if host:
                _mu.DestroyWindow(host)
            if host_reg and inst:
                _mu.UnregisterClassW(host_cls, inst)
            return
        try:
            while _mu.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _mu.TranslateMessage(ctypes.byref(msg))
                _mu.DispatchMessageW(ctypes.byref(msg))
        finally:
            if hook:
                _mu.UnhookWinEvent(hook)
            if sentinel:
                _mu.DestroyWindow(sentinel)
            if host:
                _mu.DestroyWindow(host)
            with self._lock:
                if self._gen == gen:
                    self._sentinel = self._host = self._tid = 0
            if host_reg and inst:
                _mu.UnregisterClassW(host_cls, inst)

    @staticmethod
    def _lease_path():
        return _GHOST_DIR / f"occ-{os.getpid()}.lease"

    def _write_lease(self):
        try:
            _GHOST_DIR.mkdir(parents=True, exist_ok=True)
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
            if not _GHOST_DIR.is_dir():
                return False
            me = os.getpid()
            for f in _GHOST_DIR.glob("occ-*.lease"):
                try:
                    pid = int(f.stem.split("-", 1)[1])
                except ValueError:
                    continue
                if pid == me:
                    continue
                if _alive_pid(pid):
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
                _mu.PostMessageW(self._host, _OCC_WM_POKE, int(max(0, follow_ms)), 0)
        return True

    def poke(self, follow_ms=0):
        """Lightweight re-emit of EVENT_OBJECT_SHOW while active (<0.1ms)."""
        with self._lock:
            if not self._active or not self._host:
                return False
            _mu.PostMessageW(self._host, _OCC_WM_POKE, int(max(0, follow_ms)), 0)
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
            _mu.PostMessageW(self._host, _OCC_WM_CYCLE, int(max(16, gap_ms)), int(max(0, follow_ms)))
            return True

    def release(self):
        """Stop keeping occluded windows awake and emit EVENT_OBJECT_HIDE only when no other live winhands
        session holds an active OcclusionKeeper lease."""
        with self._lock:
            was = self._active
            self._active = False
            self._drop_lease()
            if was and self._host and not self._other_occ_active():
                _mu.PostMessageW(self._host, _OCC_WM_HIDE, 0, self._sentinel)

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
                        _mu.PostMessageW(host, _OCC_WM_STOP, 1 if emit_hide else 0, sentinel)
                    elif tid:
                        _mu.PostThreadMessageW(tid, 0x0012, 0, 0)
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
                    _mu.PostMessageW(host, _OCC_WM_STOP, 1 if emit_hide else 0, sentinel)
                elif tid:
                    _mu.PostThreadMessageW(tid, 0x0012, 0, 0)
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(1.5)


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
        self._proc = _WINEVENTPROC(self._event)  # kept alive: the hook calls it from its own thread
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
        _fast_gil(True)
        self._si = True
        self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-dialogs")
        self.thread.start()
        self.ready.wait(1)

    def watch(self, pid):
        if pid and pid not in self.watched and self.running() and self.tid:
            self.watched.add(pid)
            _mu.PostThreadMessageW(self.tid, 0x8001, pid, 0)  # WM_APP + 1: the hook belongs to its thread

    def stop(self):
        if self.running() and self.tid:
            _mu.PostThreadMessageW(self.tid, 0x0012, 0, 0)  # WM_QUIT
            self.thread.join(1)
        self.thread = self.tid = None
        self.watched = set()
        if self._si:
            _fast_gil(False)
            self._si = None

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create the queue before tid is published
        self.tid = _mk.GetCurrentThreadId()
        hooks = [_mu.SetWinEventHook(0x8000, 0x8002, None, self._proc, 0, 0, 0x0002)]  # CREATE..SHOW; OUTOFCONTEXT|SKIPOWN
        self.ready.set()
        try:
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if not msg.hWnd and msg.message == 0x8001:  # watch(pid): EVENT_OBJECT_LOCATIONCHANGE of that process
                    hooks.append(_mu.SetWinEventHook(0x800B, 0x800B, None, self._proc, msg.wParam, 0, 0x0002))
                    continue
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hook in hooks:
                if hook:
                    _mu.UnhookWinEvent(hook)


def _root_owner(h):
    """The window at the top of the chain of owners of `h` (itself when it has none)."""
    return watchdog.root_owner(_u32, h) if hasattr(_u32, "GetAncestor") else 0


def _popup_owner(h):
    """Main window of one of Chromium's own popups (bubble such as "Restore pages?", menu, tooltip), else 0."""
    try:
        if not _class_name(h).startswith("Chrome_WidgetWin_") or _u32.GetAncestor(h, 2) != h:
            return 0  # GA_ROOT: an embedded browser view is a child window, not a popup
        root = _root_owner(h)
        return root if root and root != h else 0
    except Exception:
        return 0


def _owned(owner):
    """Top-level windows owned (directly or not) by `owner`."""
    out = []

    @_ENUM_PROC
    def cb(h, _):
        if h != owner and _root_owner(h) == owner:
            out.append(h)
        return True
    _u32.EnumWindows(cb, 0)
    return out


def _list_window(owner, box):
    """(hwnd, rect) of the window where Chromium shows the open <select> whose rect is `box`, else (0, None). It hangs
    from the box, left sides aligned: a bubble of the browser over the page is not taken for it."""
    r = ctypes.wintypes.RECT()
    for p in _owned(owner):
        if (_u32.IsWindowVisible(p) and _popup_owner(p) and _u32.GetWindowRect(p, ctypes.byref(r))
                and abs(r.left - box[0]) <= 12 and (abs(r.top - box[3]) <= 12 or abs(r.bottom - box[1]) <= 12)):
            return p, (r.left, r.top, r.right, r.bottom)
    return 0, None


def _moved_popups(owner):
    """{popup: (x, y)} of `owner`'s popups that a watchdog moved off-screen, and where they were. Forgets them."""
    out = {}
    try:
        for h in _owned(owner):
            at = watchdog.unpack(_mu.GetPropW(h, watchdog.FROM))
            if at:
                _mu.RemovePropW(h, watchdog.FROM)
                out[h] = at
    except Exception:
        pass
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


_DESKTOP_CLASSES = {"Progman", "WorkerW"}  # the desktop always sits at the bottom of the Z-order


def _adjust_to_fit(rect, area):
    """gfx::Rect::AdjustToFit: shrink/shift rect (l, t, r, b) so it fits inside area (l, t, r, b)."""
    def axis(o, s, ao, asz):
        s = min(asz, s)
        return (ao if o < ao else min(ao + asz, o + s) - s), s
    x, w = axis(rect[0], rect[2] - rect[0], area[0], area[2] - area[0])
    y, h = axis(rect[1], rect[3] - rect[1], area[1], area[3] - area[1])
    return x, y, x + w, y + h


def _zoomed_rect(rc):
    """Rect of a maximized window whose normal rect is `rc`: the work area of its monitor and the frame around it."""
    l, t, r, b = _screen_area((rc.left, rc.top, rc.right, rc.bottom))
    size = getattr(_u32, "GetSystemMetrics", lambda i: 0)
    f = size(32) + size(92)  # SM_CXSIZEFRAME + SM_CXPADDEDBORDER
    return l - f, t - f, r + f, b + f


def _work_area(hm):
    """rcWork (l, t, r, b) of monitor handle hm, else None."""
    mon_info = getattr(_u32, "GetMonitorInfoW", None)
    mi = _MONITORINFO(ctypes.sizeof(_MONITORINFO))
    try:
        if hm and mon_info and mon_info(hm, ctypes.byref(mi)):
            w = mi.rcWork
            return w.left, w.top, w.right, w.bottom
    except Exception:
        pass
    return None


def _chromium_box(rect, zoomed):
    """Screen region Chromium's occlusion tracker uses for a root window whose GetWindowRect was `rect`: a maximized
    window only spans its monitor's work area, and nothing outside the virtual screen counts."""
    if zoomed:
        from_rect = getattr(_u32, "MonitorFromRect", None)
        try:
            work = _work_area(from_rect and from_rect(ctypes.byref(ctypes.wintypes.RECT(*rect)), 2))
        except Exception:
            work = None
        if work:
            rect = _adjust_to_fit(rect, work)
    vx0, vy0, vx1, vy1 = _virtual_bounds()
    return max(rect[0], vx0), max(rect[1], vy0), min(rect[2], vx1), min(rect[3], vy1)


def _see_through(x):
    """Does this window let see what is behind it, or can we not tell? Click-through, layered unless it is fully opaque
    without a color key, not a rectangle, or cloaked."""
    ex = getattr(_u32, "GetWindowLongW", lambda *a: 0)(x, -20) & 0xFFFFFFFF
    if ex & 0x20:                                    # WS_EX_TRANSPARENT
        return True
    if ex & 0x80000:                                 # WS_EX_LAYERED
        alpha, flags = ctypes.c_ubyte(0), _W.DWORD(0)
        get_attr = getattr(_u32, "GetLayeredWindowAttributes", None)
        try:
            ok = bool(get_attr and get_attr(x, None, ctypes.byref(alpha), ctypes.byref(flags)))
        except Exception:
            ok = False
        if not ok or (flags.value & 2 and alpha.value < 255) or flags.value & 1:  # LWA_ALPHA < 255 / LWA_COLORKEY
            return True
    rgn_box = getattr(_u32, "GetWindowRgnBox", None)
    if rgn_box:
        try:
            if rgn_box(x, ctypes.byref(ctypes.wintypes.RECT())) == 3:  # COMPLEXREGION
                return True
        except Exception:
            pass
    try:
        return _is_cloaked(x)
    except Exception:
        return False


def _occluder_rect(x):
    """(l, t, r, b) that top-level window x occludes for Chromium's NativeWindowOcclusionTrackerWin, else None.
    Mirrors gfx::IsWindowVisibleAndFullyOpaque, so a ghost slot winhands calls uncovered is one where Blink keeps
    painting and handling input: the primary taskbar (Shell_TrayWnd) DOES occlude; other tool windows (incl.
    secondary-monitor taskbars), click-through, cloaked and non-Chromium popup windows never do; layered windows only
    when fully opaque without a color key; a maximized window only over its monitor's work area (its invisible
    resize border overhangs the taskbar and neighbouring monitors)."""
    if getattr(_u32, "IsIconic", lambda _: 0)(x):
        return None
    cls = _class_name(x)
    if cls in _DESKTOP_CLASSES:
        return None
    get_long = getattr(_u32, "GetWindowLongW", lambda *a: 0)
    ex = get_long(x, -20) & 0xFFFFFFFF
    if ex & 0x80 and cls != "Shell_TrayWnd":         # WS_EX_TOOLWINDOW
        return None
    if _see_through(x):
        return None
    r = ctypes.wintypes.RECT()
    if not _u32.GetWindowRect(x, ctypes.byref(r)) or r.right <= r.left or r.bottom <= r.top:
        return None
    if (get_long(x, -16) & 0x80000000 and not cls.startswith("Chrome_WidgetWin_")    # WS_POPUP
            and cls != "Shell_TrayWnd"):
        return None
    rect = (r.left, r.top, r.right, r.bottom)
    if getattr(_u32, "IsZoomed", lambda _: 0)(x):
        mon_from = getattr(_u32, "MonitorFromWindow", None)
        try:
            work = _work_area(mon_from and mon_from(x, 2))  # MONITOR_DEFAULTTONEAREST
        except Exception:
            work = None
        if work:
            rect = _adjust_to_fit(rect, work)
    return rect


def _rect_covered(box, target_hwnd=0, stop_after=0, only=None, hwnds=None):
    """True when windows Chromium counts as occluding (see _occluder_rect) completely cover `box`
    (single window or vertical union of stacked windows along a strip).
    target_hwnd > 0: check only windows strictly above target_hwnd in Z-order (current position).
    target_hwnd < 0: check all windows except -target_hwnd (predicts occlusion once parked at HWND_BOTTOM).
    target_hwnd == 0: check all windows.
    stop_after > 0: check windows up to and including stop_after (predicts occlusion slotted right behind stop_after).
    only: optional set/collection of hwnds to consider (e.g. windows originally above a ghosted browser).
    hwnds: optional pre-captured _top_hwnds() list to avoid redundant EnumWindows scans."""
    bx0, by0, bx1, by1 = box
    if bx1 <= bx0 or by1 <= by0:
        return True
    if hwnds is None:
        try:
            hwnds = _top_hwnds()
        except Exception:
            return False
    skip = -target_hwnd if target_hwnd < 0 else 0
    intervals = []
    for x in hwnds:
        if target_hwnd > 0 and x == target_hwnd:
            break
        if not ((skip and x == skip) or (only is not None and x not in only)):
            rc = _occluder_rect(x)
            if rc and rc[0] <= bx0 and rc[2] >= bx1 and rc[3] > by0 and rc[1] < by1:
                if rc[1] <= by0 and rc[3] >= by1:
                    return True
                intervals.append((max(by0, rc[1]), min(by1, rc[3])))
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


_RECT_COVERED_ORIG = _rect_covered


def _uncovered(h, box):
    """Is some part of the screen box, all of it on window h, not under the windows in front of h? Any of them counts, a
    borderless game too (_rect_covered only knows what Chromium takes as a cover)."""
    left = [box]
    for x in _top_hwnds():
        if x == h:
            break
        r = ctypes.wintypes.RECT()
        if _u32.IsIconic(x) or _see_through(x) or not _frame_rect(x, r):
            continue
        parts = []
        for a, b, c, d in left:
            u0, v0, u1, v1 = max(a, r.left), max(b, r.top), min(c, r.right), min(d, r.bottom)
            parts += [(a, b, c, d)] if u1 <= u0 or v1 <= v0 else [
                p for p in ((a, b, c, v0), (a, v1, c, d), (a, v0, u0, v1), (u1, v0, c, v1)) if p[0] < p[2] and p[1] < p[3]]
        left = parts
        if not left:
            return False
    return True


def _in_sight(h, box):
    """Does any part of the screen box show window h? By the windows in front of it, and also point by point: one of
    them can let see through without saying so."""
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return False
    if _uncovered(h, box):
        return True
    xs, ys = ((*range(a, b, max(8, (b - a) // 40)), b - 1) for a, b in ((x0, x1), (y0, y1)))
    root = lambda w: _u32.GetAncestor(w, 2) or w  # GA_ROOT
    return any(root(_u32.WindowFromPoint(_W.POINT(x, y))) == h for y in ys for x in xs)


def _is_cloaked(h):
    """Is it hidden by Windows: on another virtual desktop, or a suspended store app?"""
    get, cloaked = getattr(_dwm, "DwmGetWindowAttribute", None), ctypes.c_int(0)
    return bool(get and get(h, 14, ctypes.byref(cloaked), 4) == 0 and cloaked.value)  # DWMWA_CLOAKED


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


_GHOST_EDGE_ORIG = _ghost_edge


def _pick_ghost_slot(w, h_px, h=0):
    """Pick (gx, gy, z_after, uncovered) for parking a Chromium ghost using a single _top_hwnds() snapshot.
    Prefers an uncovered 1px edge at HWND_BOTTOM (z_after=1). If every monitor edge is covered below fg
    (e.g. single-monitor desktop with a full-screen background host like TextInputHost behind maximized fg),
    slots right behind fg (z_after=fg) at an edge whose 1px strip is uncovered by fg — keeping 0 visible DWM
    frame pixels on screen (8px invisible resize border sits off-screen) while Chromium stays VISIBLE.
    Never promotes windows to HWND_TOPMOST (single-monitor maximized/fullscreen cases use OcclusionKeeper)."""
    th = -h if h else 0
    if _ghost_edge is _GHOST_EDGE_ORIG and _rect_covered is _RECT_COVERED_ORIG:
        try:
            hwnds = _top_hwnds()
        except Exception:
            hwnds = []
        candidates = _ghost_candidates(w, h_px)
        for px, py, strip in candidates:
            if not _rect_covered(strip, target_hwnd=th, hwnds=hwnds):
                return px, py, 1, True
        fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
        if fg and fg != h and _user_window(fg):
            for px, py, strip in candidates:
                if not _rect_covered(strip, target_hwnd=th, stop_after=fg, hwnds=hwnds):
                    return px, py, fg, True
        return candidates[0][0], candidates[0][1], 1, False
    vx0, _, _, _ = _virtual_bounds()
    gx, gy = _ghost_edge(w, h_px, skip_hwnd=h)
    edge_x = vx0 if gx < vx0 else gx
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

    @_ENUM_PROC
    def cb(h, _):
        r = ctypes.wintypes.RECT()
        if h != owner and _root_owner(h) == owner and _u32.GetWindowRect(h, ctypes.byref(r)) and _is_parked_rect(r, h):
            out.append(h)
        return True
    _u32.EnumWindows(cb, 0)
    return out


def _parked_far(h):
    """True when window `h` sits at one of the far off-screen Ghost Mode slots, whichever session parked it."""
    r = ctypes.wintypes.RECT()
    if not h or not getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r)):
        return False
    return -30000 < r.left <= -10000


def _screen_area(rect):
    """Work area of the monitor nearest to `rect`, else the whole virtual screen."""
    near = getattr(_u32, "MonitorFromRect", None)
    try:
        area = _work_area(near and near(ctypes.byref(ctypes.wintypes.RECT(*rect)), 2))
    except Exception:
        area = None
    return area or _virtual_bounds()


def _on_screen(rect):
    """Can the user see and grab a window at `rect`? A sliver at the edge of a monitor does not count."""
    x0, y0, x1, y1 = rect
    ax0, ay0, ax1, ay1 = _screen_area(rect)
    return (min(x1, ax1) - max(x0, ax0) >= min(240, x1 - x0)
            and min(y1, ay1) - max(y0, ay0) >= min(120, y1 - y0))


def _is_stray(h):
    """A browser window that only shows a sliver at the side of a monitor. Chromium opens a new window beside the last
    one it used; when that one is parked off-screen the new one ends up here, and nobody parked it."""
    r = ctypes.wintypes.RECT()
    if (_u32.IsIconic(h) or not _u32.IsWindowVisible(h) or not _u32.GetWindowRect(h, ctypes.byref(r))
            or r.right - r.left < 240 or _is_parked_rect(r, h)):
        return False
    ax0, _, ax1, _ = _screen_area((r.left, r.top, r.right, r.bottom))
    return min(r.right, ax1) - max(r.left, ax0) < 120


def _mouse_on(h):
    """Is the user clicking or dragging window h itself? Then they see it, and it is where they want it."""
    r, p = ctypes.wintypes.RECT(), inputs._cursor()
    if _u32.GetAsyncKeyState(1) & 0x8000 or _u32.GetAsyncKeyState(2) & 0x8000:
        return True
    return bool(p and _u32.GetWindowRect(h, ctypes.byref(r)) and r.left <= p[0] < r.right and r.top <= p[1] < r.bottom)


def _sane_placement(wp):
    """Make sure a saved placement brings the window back where the user can see it. A window minimized while it was
    parked keeps an off-screen "normal" position, which Chromium clamps to a sliver on the left edge: saving that as
    the original position left the user with a window they could not see. Changes and returns `wp`."""
    n = wp.rcNorm
    if _on_screen((n.left, n.top, n.right, n.bottom)):
        return wp
    ax0, ay0, ax1, ay1 = _screen_area((0, 0, 1, 1))  # primary monitor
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

_GHOST_DIR = pathlib.Path(os.environ.get("LOCALAPPDATA") or pathlib.Path.home()) / "winhands"


def _ghost_file(pid=None):
    return _GHOST_DIR / f"ghosts-{pid or os.getpid()}.json"


def _alive_pid(pid):
    h = _mk.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = _W.DWORD()
        return bool(_mk.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        _mk.CloseHandle(h)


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
        files = [f for f in _GHOST_DIR.glob("ghosts-*.json") if f != _ghost_file()]
    except OSError:
        return None
    for f in files:
        try:
            v = json.loads(f.read_text(encoding="utf-8")).get(str(int(h)))
            if v:
                return _WP(ctypes.sizeof(_WP), v[0], v[1], P(v[2], v[3]), P(v[4], v[5]), ctypes.wintypes.RECT(*v[6:10]))
        except (OSError, ValueError, AttributeError, IndexError, TypeError):
            continue
    return None


def free_children():
    """Windows that a dead winhands left marked as child windows (inputs._as_child) are normal ones again: marked, they
    cannot come to the front."""
    @_ENUM_PROC
    def cb(h, _):
        pid = _mu.GetPropW(h, inputs.MARKED)
        if pid and not _alive_pid(pid):
            _u32.SetWindowLongW(h, -16, _u32.GetWindowLongW(h, -16) & ~0x40000000)
            _mu.RemovePropW(h, inputs.MARKED)
        return True
    try:
        _u32.EnumWindows(cb, 0)
    except Exception:
        pass  # the parked windows matter more


def _left_away(h):
    """Did a parked window stay off-screen or as a sliver at the side of a monitor, or will it open there? One that was
    minimized while it was parked does: Windows took the parking place for its normal one."""
    if _u32.IsIconic(h):
        wp = _WP(ctypes.sizeof(_WP))
        n = wp.rcNorm
        return bool(_u32.GetWindowPlacement(h, ctypes.byref(wp))) and not _on_screen((n.left, n.top, n.right, n.bottom))
    r = ctypes.wintypes.RECT()
    return bool(_u32.GetWindowRect(h, ctypes.byref(r))) and (_is_parked_rect(r, h) or _is_stray(h))


def recover_ghosts():
    """Put back the windows that a dead winhands left parked off-screen at (-16000, 0), minimized where they were.
    A window the user already moved back on screen is left alone. Returns how many were restored."""
    n = 0
    free_children()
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
            if not _u32.IsWindow(h) or not _left_away(h):
                continue
            if WindowLocks().other_active(h):
                continue  # another live winhands session took over this window: do not minimize under it
            P = ctypes.wintypes.POINT
            iconic = bool(_u32.IsIconic(h))  # the user minimized it since: it stays so
            opened = not iconic and getattr(_u32, "GetForegroundWindow", lambda: 0)() == h and _is_stray(h)
            was_vis = v[1] in (1, 3) and not iconic and not opened
            wp = _WP(ctypes.sizeof(_WP), v[0] | (2 if v[1] == 3 else 0), 4 if was_vis else 7, P(v[2], v[3]), P(v[4], v[5]),
                     ctypes.wintypes.RECT(*v[6:10]))
            _sane_placement(wp)
            if opened:  # the user has it in front, as a sliver: now they see it
                wp.showCmd = 3 if wp.flags & 2 else 9  # SW_SHOWMAXIMIZED else SW_RESTORE
            style = getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -16)
            if style & 0x40000000:  # marked as a child window by a session that died meanwhile (inputs._as_child)
                _u32.SetWindowLongW(h, -16, style & ~0x40000000)
            for dlg in _owned_offscreen(h):  # its dialogs were parked too: on screen again when it is restored
                _u32.SetWindowPos(dlg, 0, wp.rcNorm.left + 60, wp.rcNorm.top + 60, 0, 0, 0x0015)  # NOSIZE|NOZORDER|NOACTIVATE
            for dlg in _owned(h):
                _restore_alpha(dlg)
            if not was_vis and not opened:
                _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE: back to the taskbar, never steals focus
            _u32.SetWindowPlacement(h, ctypes.byref(wp))
            if was_vis:
                fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                after = fg if (fg and fg != h) else 1
                if (wp.flags & 2) or v[1] == 3:
                    style = getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                    getattr(_u32, "SetWindowLongW", lambda *a: 0)(h, -16, style | 0x01000000)
                    x0, y0, x1, y1 = _zoomed_rect(wp.rcNorm)
                    _slot_behind(h, after, x0, y0, x1 - x0, y1 - y0, 0x0010 | 0x0020)
                else:
                    _slot_behind(h, after, 0, 0, 0, 0, 0x0013)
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

    def _remove_claim(self, h, locked=False):
        f = self._file(h)

        def _unlink_if_mine():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if int(data.get("pid", 0)) == os.getpid():
                    f.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass

        if locked:
            _unlink_if_mine()
            return
        hm = _mk.CreateMutexW(None, False, f"{self._prefix}-hwnd-{int(h)}")
        if not hm:
            _unlink_if_mine()
            return
        acquired = False
        try:
            rc = _mk.WaitForSingleObject(hm, 0)
            if rc in (0, 0x00000080):  # WAIT_OBJECT_0 | WAIT_ABANDONED: safe against concurrent acquirer
                acquired = True
                _unlink_if_mine()
        finally:
            if acquired:
                _mk.ReleaseMutex(hm)
            _mk.CloseHandle(hm)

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
        waited = time.monotonic() - t0  # before the lease is written: a slow disk is not another session
        with self._rlock:
            self._ensure_atexit()
            self._held[h] = (hm, tid)
            self._claimed.add(h)
        self._write_claim(h, "busy")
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
                    self._remove_claim(h, locked=True)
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
_CAPTION = ("minimizar", "minimize", "maximizar", "maximize", "restaurar", "restore")


def browser_action(spec):
    """What a Chromium browser shortcut does, as ("button", key of _BTN) / ("tab", "next"|"prev"|index|"last") /
    ("close_tab", None), or None for keys the page should get (ctrl+a/c/v, an app's own ctrl+s...)."""
    k = "+".join(p.strip().lower().replace("control", "ctrl") for p in spec.split("+"))
    k = k.replace("pagedown", "pgdn").replace("pageup", "pgup")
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


_mu.SetPropW.argtypes, _mu.SetPropW.restype = (_W.HWND, _W.LPCWSTR, _W.HANDLE), _W.BOOL
_mu.GetPropW.argtypes, _mu.GetPropW.restype = (_W.HWND, _W.LPCWSTR), _W.HANDLE
_mu.RemovePropW.argtypes, _mu.RemovePropW.restype = (_W.HWND, _W.LPCWSTR), _W.HANDLE
_PICKED = "winhands-picked"  # window property every session can read: when the user picked that window


def _tell_picked(h):
    _mu.SetPropW(h, _PICKED, int(time.monotonic() * 1000) & 0x7FFFFFFF | 1)


def _forget_picked(h):
    _mu.RemovePropW(h, _PICKED)


def _told_picked(h, secs=5.0):
    """Did a guard, of this or another session, just see the user pick window `h`?"""
    t = _mu.GetPropW(h, _PICKED) or 0
    return bool(t) and ((int(time.monotonic() * 1000) | 1) - t) & 0x7FFFFFFF < secs * 1000


PICK_IDLE = 1.5  # s: on a loaded PC the foreground event arrives well after the click that caused it


def _is_switcher(h):
    """The taskbar, its thumbnails or the task switcher (any window of the shell but a folder)."""
    root = _u32.GetAncestor(h, 2) or h
    cls = _class_name(root)
    return cls in SWITCHERS or (cls not in ("CabinetWClass", "#32770") and _exe(_pid(root)).lower() == "explorer.exe")


LENT_MAX = 30.0  # seconds a browser bubble may hold the front while no window is in view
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
        self._move_proc = _WINEVENTPROC(self._move_event)
        self.hk_vk, self._busy, self.block_f22 = 0, False, True
        self._gil_held = False
        self.prev, self.target = 0, 0
        self._last_cursor = None
        self._cursor_moved = 0.0
        self._lbtn_t = 0.0
        self._alt_t = 0.0
        self._kbd_switch_t = 0.0
        self._switch_click_t = -9.0  # when the user last pressed the mouse on the taskbar or a thumbnail
        self._user_min_t = 0.0     # when the user last minimized the window they had in front
        self._user_min_h = 0       # which one it was
        self.done_grace = False    # True only during the short post-done() tail, NEVER between active steps
        self._retry_t = 0.0        # when to try again to give the front back (0: nothing pending)
        self._outside = 0          # last window in front that this session does not drive
        self._lent = 0             # window that had the front when a bubble of a driven window took it
        self._lent_retry = 0.0     # a failed return is not tried again before this
        self._lent_end = 0.0       # when it goes back even if the bubble is still open
        self._stray = None         # (hwnd, when to look, give up at): browser window that came up maybe out of view
        self.on_stray = None       # on_stray(hwnd): the user picked a window that shows only a sliver
        self.on_summon = None      # on_summon(hwnd): the user picked a parked window (server unparks it)
        self.on_minimize = None    # on_minimize(hwnd): the user minimized a driven window (server ghosts it)
        self.on_reveal = None      # on_reveal(hwnd): the user minimized/moved/closed covering window (reveal shielded ghosts)
        self.on_background = None  # on_background(hwnd): user switched away from a driven Chromium window (keep awake)
        self.on_visibility = None  # on_visibility(hwnd) or on_visibility(): foreground/minimize/movesize changed

    def _notify_visibility(self, hwnd=0):
        cb = self.on_visibility
        if not cb:
            return
        try:
            cb(hwnd)
        except TypeError:
            try:
                cb()
            except Exception:
                pass
        except Exception:
            pass

    def _poll_switch_keys(self, now=None):
        """Track recent keyboard window-switching chords (Alt+Tab, Alt+Esc, Win+Tab, Win+1..9).
        Ignores Spanish AltGr (VK_RMENU) and non-switching Win shortcuts like Win+Shift+S / Win+V."""
        gaks = getattr(_u32, "GetAsyncKeyState", None)
        if not gaks:
            return False
        now = time.monotonic() if now is None else now
        try:
            ralt = bool(gaks(0xA5) & 0x8000)  # AltGr on non-US keyboards: never treat as Alt+Tab
            shift = bool(gaks(0x10) & 0x8000)
            win_s = (gaks(0x5B) & 0x8001) or (gaks(0x5C) & 0x8001)
            win_down = bool((gaks(0x5B) & 0x8000) or (gaks(0x5C) & 0x8000))
            win_sw = bool(win_s and not shift and (
                (gaks(0x09) & 0x8001) or any(gaks(vk) & 0x8001 for vk in range(0x31, 0x3A))
                or (win_down and not (gaks(0x53) & 0x8001) and not (gaks(0x56) & 0x8001) and not (gaks(0x44) & 0x8001))
            ))
            alt_s = 0 if ralt else (gaks(0xA4) or gaks(0x12))
            alt_down = bool(alt_s & 0x8000)
            alt_recent = bool(alt_s & 0x8001) or (now - self._alt_t < 0.4)
            if alt_s & 0x8001:
                self._alt_t = now
            tab_esc = bool((gaks(0x09) & 0x8001) or (gaks(0x1B) & 0x8001))
            if win_sw or (alt_recent and tab_esc) or (alt_down and (now - self._kbd_switch_t < 0.8)):
                self._kbd_switch_t = now
                return True
        except Exception:
            pass
        return (now - self._kbd_switch_t) < 0.6

    def _kbd_switched(self):
        now = time.monotonic()
        return self._poll_switch_keys(now)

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
        root = (_root_owner(fg) or fg) if fg else 0
        self.until = float("inf")
        self.done_grace = False
        pt = _W.POINT()
        if getattr(_u32, "GetCursorPos", lambda *a: 0)(ctypes.byref(pt)):
            self._last_cursor = (pt.x, pt.y)
        gaks = getattr(_u32, "GetAsyncKeyState", None)
        if gaks:
            for vk in (0x01, 0x5B, 0x5C, 0xA4, 0xA5, 0x12, 0x09, 0x1B, *range(0x31, 0x3A)):
                try:
                    gaks(vk)
                except Exception:
                    pass
        if root and root in self.hwnds:
            if self.user and _u32.IsWindow(self.user):
                self._give_back(fg)
        else:
            self._outside = fg
            if not self._follow(fg):
                self.user = 0
        if not self._gil_held:
            _fast_gil(True)
            self._gil_held = True
        if (self.user or self.target or fg) and self.watch():
            self.ready.wait(1)
        elif self.tid:
            _mu.PostThreadMessageW(self.tid, 0x0400, 0, 0)  # WM_USER: wake the loop so it starts polling

    def watch(self):
        """Start the guard's thread. It sleeps until a window comes to the front. True when it was not running."""
        if self.thread and self.thread.is_alive():
            return False
        self.ready.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="winhands-focus")
        self.thread.start()
        return True

    def disarm(self, grace=30.0, done=False):
        """A run ended: keep watching while the agent thinks between steps (Chromium activates itself seconds
        after the input that woke it). done() ends the task: then only a short tail (done=True)."""
        self.target = self._target_hwnd()
        self.hwnds |= self._driven()
        self.done_grace = bool(done)
        self.until = time.monotonic() + grace
        if self._gil_held:
            _fast_gil(False)
            self._gil_held = False

    def _event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        if DEBUG_FOCUS:
            self.trace.append((round(time.monotonic(), 3), hwnd, f"event busy={self._busy} user={self.user} "
                               f"until={round(self.until - time.monotonic(), 1)} driven={sorted(self.hwnds)}"))
        if self._busy:  # reclaiming pumps messages: a nested foreground event is the one we caused
            return
        try:
            self._note_stray(hwnd)
        except Exception:
            pass
        if self.user:
            fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
            if fg and (fg == self.user or _root_owner(fg) == self.user):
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
        if not hwnd or id_object != 0 or id_child != 0:
            return
        d = self.desk() if callable(self.desk) else self.desk
        if d and getattr(d, "_is_internal_min", lambda _: False)(hwnd):
            return
        _mu.RemovePropW(hwnd, _PICKED)
        prev = getattr(self, "prev", 0)
        if (d and hwnd in (getattr(d, "ghosts", None) or ()) and self.on_summon
                and prev and hwnd in (prev, _root_owner(prev))  # it had the foreground, or a bubble of it
                and inputs.user_idle() < PICK_IDLE and self._picked(0)):
            # A parked window had the foreground off-screen, so its taskbar button minimized it: the user clicked it
            # to see it, they cannot be minimizing a window that is not on their screen.
            self._hand_over(hwnd, "user picked a parked window that had the foreground")
            return
        if hwnd == self.user:
            self._user_min_t, self._user_min_h = time.monotonic(), hwnd
        if time.monotonic() > self.until:
            if d and hwnd in (getattr(d, "ghosts", None) or ()) and self.on_minimize:
                self.on_minimize(hwnd)  # still parked: left like this, Windows would open it off-screen
            return
        self._notify_visibility(hwnd)
        win_h = getattr(d, "_win_hwnd", 0) if d else 0
        if self.on_minimize and (hwnd in self._live_hwnds() or hwnd == self.target or (win_h and hwnd == win_h)):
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
        has_occ = bool(d and getattr(d, "_occluded_ghosts", None))
        if self.on_reveal and (hwnd == self.user or has_occ):
            self.trace.append((round(time.monotonic(), 3), hwnd, "user minimized covering window -> reveal"))
            try:
                self.on_reveal(hwnd)
            except Exception:
                pass

    def _move_event(self, hook, event, hwnd, id_object, id_child, tid, ms):
        """User moved or resized a window (e.g. dragged/un-maximized their covering window to see Brave beside it)."""
        if not hwnd or id_object != 0 or id_child != 0 or time.monotonic() > self.until:
            return
        self._notify_visibility(hwnd)
        d = self.desk() if callable(self.desk) else self.desk
        has_occ = bool(d and getattr(d, "_occluded_ghosts", None))
        if self.on_reveal and (hwnd == self.user or (self.user and _root_owner(hwnd) == self.user) or has_occ):
            self.trace.append((round(time.monotonic(), 3), hwnd, "user moved/resized window -> reveal"))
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
        try:
            inputs._raw(*ev)
        except OSError:
            return False  # Windows refuses input (locked PC, another desktop): that must not end the agent's step
        msg, end, got = ctypes.wintypes.MSG(), time.monotonic() + 0.1, False
        if not (self.thread and threading.get_ident() == self.thread.ident):
            time.sleep(0.03)  # the WM_HOTKEY lands on the guard's thread: our process got the input all the same
            end = 0
        while time.monotonic() < end:
            if _u32.PeekMessageW(ctypes.byref(msg), None, 0x0312, 0x0312, 1):  # WM_HOTKEY, PM_REMOVE
                got = True
                break
            _u32.MsgWaitForMultipleObjects(0, None, False, 5, 0x0080)  # QS_HOTKEY: a sleep lasts 15 ms or more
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
        fg_root = (_root_owner(fg) or fg) if fg else 0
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
        if prev and _is_switcher(prev):
            return True
        if self._clicked_switcher():
            return True
        pt = _W.POINT()
        if not _u32.GetCursorPos(ctypes.byref(pt)):
            return False
        under = _u32.WindowFromPoint(pt)
        if not (under and _is_switcher(under)):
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

    def _clicked_switcher(self):
        """The user pressed the mouse on the taskbar or a thumbnail a moment ago. The thumbnail is gone by the time
        its window comes up, and the cursor is over whatever was behind it: the loop notes the click as it happens."""
        return time.monotonic() - self._switch_click_t < PICK_IDLE

    def _note_click(self, now):
        """Loop: the left button is down."""
        self._lbtn_t = now
        if now - self._switch_click_t < 0.05:
            return
        pt = _W.POINT()
        if _u32.GetCursorPos(ctypes.byref(pt)):
            under = _u32.WindowFromPoint(pt)
            if under and _is_switcher(under):
                self._switch_click_t = now

    def _clicked_exposed(self, root, prev_user):
        """True when the user clicked directly on an exposed (on-screen, non-ghosted) driven window whose cursor
        lies OUTSIDE `prev_user`'s rect (e.g. user moved/un-maximized their front window aside to watch Brave)."""
        pt = _W.POINT()
        if not getattr(_u32, "GetCursorPos", lambda *a: 0)(ctypes.byref(pt)):
            return False
        if prev_user:
            ur = ctypes.wintypes.RECT()
            if getattr(_u32, "GetWindowRect", lambda *a: 0)(prev_user, ctypes.byref(ur)):
                if ur.left <= pt.x < ur.right and ur.top <= pt.y < ur.bottom:
                    return False  # cursor was inside the user's covering window: never treat as clicking behind it
        under = getattr(_u32, "WindowFromPoint", lambda *a: 0)(pt)
        if not under:
            return False
        under_root = _root_owner(under) or under
        if under_root != root:
            return False
        now = time.monotonic()
        gaks = getattr(_u32, "GetAsyncKeyState", None)
        if gaks:
            try:
                if gaks(0x01) & 0x8001:
                    self._lbtn_t = now
                    return True
            except Exception:
                pass
        return (now - self._lbtn_t) < 0.6

    def _note_stray(self, h):
        """A browser window came to the front: look at it again in a moment, in case it shows only a sliver. The wait
        lets a session give the foreground back first when the window came up because of an agent."""
        if not h or not self.on_stray or inputs.consent or inputs.user_idle() >= PICK_IDLE:
            return
        root = _root_owner(h) or h
        if self._stray and self._stray[0] == root:
            return
        if (not _class_name(root).startswith("Chrome_WidgetWin_") or not (_u32.IsIconic(root) or _is_stray(root))
                or _exe(_pid(root)).lower() not in BROWSERS or _mouse_on(root)):
            return
        due = time.monotonic() + (0.1 if self._picked(self.prev) or self._kbd_switched() else 0.35)
        self._stray = (root, due, due + 1.0)

    def _check_stray(self, now):
        root, due, end = self._stray
        fg = _u32.GetForegroundWindow()
        if not fg or (_root_owner(fg) or fg) != root:
            if fg or now > end:
                self._stray = None
            return
        if now < due:
            return
        if _mouse_on(root):
            self._stray = None
        elif _is_stray(root):
            self._stray = None
            _tell_picked(root)
            self.trace.append((round(now, 3), root, "user picked a window that was almost off-screen"))
            self.on_stray(root)
        elif now > end or not _u32.IsIconic(root):
            self._stray = None

    def _hand_over(self, root, why):
        self.hwnds.discard(root)
        self.user = root
        self._switch_click_t = -9.0
        _tell_picked(root)
        self.trace.append((round(time.monotonic(), 3), root, why))
        if self.on_summon:
            self.on_summon(root)

    def _picked_parked(self, h, prev):
        """Root of the parked window the user just picked in the taskbar or the task switcher, else 0. Holds whatever
        the guard thinks is in front (nothing, or a window the user minimized) and also once it rests: a parked window
        that comes to the front unseen is no use to them."""
        if not h or h == prev or inputs.consent or inputs.user_idle() >= PICK_IDLE:
            return 0
        root = _root_owner(h) or h
        d = self.desk() if callable(self.desk) else self.desk
        if not d or not (root in (getattr(d, "ghosts", None) or ())
                         or (root in self._live_hwnds() and _parked_far(root))):
            return 0
        if (time.monotonic() - self._user_min_t < 0.5
                and not (root == self._user_min_h and self._switch_click_t > self._user_min_t)):
            # the user minimized their window and Windows activated the next one by itself. The same one is a pick only
            # with a new click on the taskbar: the one before put it away
            return 0
        if self.user and not (_u32.IsWindow(self.user) and getattr(_u32, "IsWindowVisible", lambda _: 1)(self.user)):
            return 0  # same when they closed it (from its taskbar thumbnail, say)
        if h != root or _class_name(h) == "#32770":
            # its dialog or bubble: Windows activates that one when the user picks the window. Only after a click on
            # the taskbar or from the switcher itself: they also come up by themselves
            return root if (prev and _is_switcher(prev)) or self._clicked_switcher() else 0
        return root if self._picked(prev) or self._kbd_switched() else 0

    def _follow(self, h):
        """Take h for the user's window. A minimized one is not: a session put it away while it had the front, or it is
        on its way up. Look again in a moment."""
        if _user_window(h):
            self.user = h
            return True
        if h and getattr(_u32, "IsIconic", lambda _: 0)(h):
            self._retry_t = time.monotonic() + 0.1
        return False

    def _return_lent(self, h):
        """Nobody has a window in view, and a bubble of a driven window took the front. It keeps it while it is open:
        Chromium closes a bubble that loses it. Once it closes, the front goes back to the window that had it, and only
        then: giving it back at any other time made two sessions fight over the front."""
        root = _root_owner(h) or h
        if root not in self._live_hwnds():
            self._outside, self._lent = h, 0
        elif self.user:
            self._lent = 0
        elif h != root:
            if not self._lent:
                self._lent = self._outside or _u32.GetShellWindow()
                self._lent_end = time.monotonic() + LENT_MAX
        elif self._lent:
            self._give_lent(h, root, "bubble closed")

    def _give_lent(self, h, root, why):
        """The front goes back to the window that had it, or to the desktop when that one is gone. A failure is tried
        again by the loop."""
        lent = self._lent
        if not _parked_far(root):  # its window came into view: the user has it
            self._lent = 0
            return
        if not _u32.IsWindow(lent) or _is_switcher(lent):
            lent = _u32.GetShellWindow()
        ok = bool(lent) and _give_foreground(lent)
        self._lent = 0 if ok else self._lent
        self._lent_end = self._lent_retry = time.monotonic() + 0.7
        self.trace.append((round(time.monotonic(), 3), h, f"{why}: front " + ("returned" if ok else "NOT returned")))

    def _check_lent(self, now):
        """Loop: a bubble holds the front. Give it back when it has been open too long, or the task ended, whatever
        happened to the events that should have told that it closed."""
        if now < self._lent_retry or (now < self._lent_end and now <= self.until):
            return
        h = _u32.GetForegroundWindow() or 0
        root = (_root_owner(h) or h) if h else 0
        if root and root in self._live_hwnds():
            self._give_lent(h, root, "bubble open too long" if h != root else "bubble closed")
        else:
            self._lent = 0  # the user, or another session, moved the front

    def check(self, h):
        prev, self.prev = self.prev, h
        u = self.user
        if prev and h and h != prev:
            left = _root_owner(prev) or prev
            if (_told_picked(left) and (_root_owner(h) or h) != left and inputs.user_idle() < PICK_IDLE
                    and _user_window(h) and not _is_switcher(h)):
                _forget_picked(left)  # the user went on to another window: if that one comes up now, nobody picked it
        root = self._picked_parked(h, prev)
        if root:
            self._notify_visibility(h)
            self._hand_over(root, "user picked a parked window")
            return
        clicked = self._clicked_switcher()
        if h and h != prev and clicked and not _is_switcher(h):
            self._switch_click_t = -9.0  # that click brought this window up: it says nothing about the next one
        if not h or time.monotonic() > self.until:
            if h:
                self._rest(h)
            return
        if h != prev:
            self._notify_visibility(h)
        if h == u or inputs.consent:
            return
        root = _root_owner(h) or h  # GA_ROOTOWNER: a dialog of the user's own window is theirs
        if not u:
            # User just minimized a driven window they were watching: adopt whatever window Windows focused next.
            if root not in self._live_hwnds() and self._follow(h):
                self.trace.append((round(time.monotonic(), 3), h, "user"))
            self._return_lent(h)
            return
        if root == u:
            return
        if not _u32.IsWindow(u) or getattr(_u32, "IsIconic", lambda _: 0)(u):
            # User closed or minimized their foreground window (e.g. minimized a game to watch Brave behind it)
            d = self.desk() if callable(self.desk) else self.desk
            if (root in (getattr(d, "ghosts", None) or ())
                    and root not in (getattr(d, "_occluded_ghosts", None) or ())):
                self.user = 0  # Windows activated a parked window that stays off-screen: not one the user looks at
            else:
                self.hwnds.discard(root)
                if not self._follow(h):
                    self.user = 0
            self._return_lent(h)
            if self.on_reveal:
                try:
                    self.on_reveal(u)
                except Exception:
                    pass
            return
        d = self.desk() if callable(self.desk) else self.desk
        if _told_picked(root):  # another session saw the user pick it: follow them, it did not activate itself
            if root in (getattr(d, "ghosts", None) or ()):
                self._hand_over(root, "user picked a parked window (seen by another session)")
            else:
                self.hwnds.discard(root)
                self.user = root
                self.trace.append((round(time.monotonic(), 3), h, "user (seen by another session)"))
            return
        quiet = inputs.user_idle()
        picked = clicked or (quiet < PICK_IDLE and self._picked(prev))
        idle = quiet >= (PICK_IDLE if clicked else 0.6)
        hwnds = self._live_hwnds()
        # A window winhands drives is never the user's while it works (it sits off-screen or minimized): Chromium
        # activates itself now and then on background input, even under Windows' focus lock. Another window of
        # a driven app (its popup, a newly detached browser window) counts too while idle or mid-run unless it is
        # another pre-existing top-level window the user clicked (e.g. a second Brave window watching a video).
        preexisting_user = not idle and _user_window(root) and root in (getattr(d, "before", None) or ())
        same_pid = _pid(root) in {_pid(x) for x in hwnds}
        kbd_sw = (not idle) and self._kbd_switched()
        mine = root in hwnds or (same_pid and not preexisting_user and (idle or (self.until == float("inf") and not picked and not kbd_sw)))
        live_ghosts = (set(getattr(d, "ghosts", ()) or ()) | set(getattr(d, "detached", ()) or ())) if d else set()
        is_dlg = h != root or _class_name(h) == "#32770"
        clicked_exposed = (not idle and not is_dlg and root not in live_ghosts and self._clicked_exposed(root, u))
        post_done = getattr(self, "done_grace", False) or (
            self.until != float("inf") and (self.until - time.monotonic()) <= 2.0 and not getattr(d, "win", None)
        )
        if mine and root in hwnds and not idle and not is_dlg and (
            picked or kbd_sw or clicked_exposed or (post_done and root not in live_ghosts)
        ):
            # the user clicked a parked window's taskbar button, used Alt+Tab / Win+N / Alt+Esc, clicked directly
            # on an exposed driven window beside their front window, or brought up a window after done(): hand over.
            self._hand_over(root, "user picked a parked window")
            return
        if not mine and (not idle or self.until != float("inf")):
            # the user switched windows, or between steps an app of theirs came up by itself (a game that
            # finished loading): follow, never fight
            if prev:
                inputs.fake_active.discard(_u32.GetAncestor(prev, 2) or prev)
            if self._follow(h):
                if self.on_background and d is not None:
                    bg_h = getattr(d, "_win_hwnd", 0) or 0
                    if bg_h and bg_h != root and _class_name(bg_h) == "Chrome_WidgetWin_1":
                        try:
                            self.on_background(bg_h)
                        except Exception:
                            pass
            self.trace.append((round(time.monotonic(), 3), h, "user"))
            return
        # an app winhands drives jumped up, or something came up during a step with nobody at the keyboard
        self._give_back(h)

    def _rest(self, h):
        """Between tasks, with windows still parked: keep knowing which window the user is in, and give it back when a
        parked one takes the foreground (their keys would go to a window they cannot see)."""
        d = self.desk() if callable(self.desk) else self.desk
        ghosts = getattr(d, "ghosts", None) or ()
        if not ghosts or inputs.consent:
            return
        root = _root_owner(h) or h
        if root in ghosts:
            u = self.user
            if u and u not in ghosts and _parked_far(root) and _u32.IsWindow(u) and not _u32.IsIconic(u):
                self._give_back(h)
        elif _user_window(h) and not _is_switcher(h):
            self.user = h

    def _give_back(self, h):
        u = self.user
        now = time.monotonic()
        if _parked_far(u) or getattr(_u32, "IsIconic", lambda _: 0)(u):  # put away meanwhile: they are not looking at it
            self.user = 0
            return
        self.gave = [t for t in self.gave if now - t < 2] + [now]
        if len(self.gave) > 6:
            self.trace.append((round(now, 3), h, "too many"))
            self._retry_t = now + 0.7
            return  # something keeps grabbing it: do not fight now, look again in a moment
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
        if ok:
            self._notify_visibility(u)
        self._retry_t = 0.0 if ok else now + 0.7
        ms = round((time.monotonic() - now) * 1000)
        self.trace.append((round(now, 3), h, f"given back in {ms} ms" if ok else f"give back FAILED ({ms} ms)"))

    def _loop(self):
        msg = ctypes.wintypes.MSG()
        _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.tid = _mk.GetCurrentThreadId()
        hook = _mu.SetWinEventHook(0x0003, 0x0003, None, self._proc, 0, 0, 0x0000)  # FOREGROUND; OUTOFCONTEXT: our own calls count too
        min_hook = _mu.SetWinEventHook(0x0016, 0x0016, None, self._min_proc, 0, 0, 0x0000)  # EVENT_SYSTEM_MINIMIZESTART
        move_hook = _mu.SetWinEventHook(0x000B, 0x000B, None, self._move_proc, 0, 0, 0x0000)  # EVENT_SYSTEM_MOVESIZEEND
        # a driven window whose bid for the front was refused flashes its taskbar button for seconds: a hidden,
        # never shown window hears the shell's HSHELL_FLASH and stops it at once
        shell_msg = _mu.RegisterWindowMessageW("SHELLHOOK")
        shell_win = _mu.CreateWindowExW(0x80, "Static", None, 0x80000000, 0, 0, 0, 0, None, None, None, None)
        if shell_win:
            _mu.RegisterShellHookWindow(shell_win)
        self.ready.set()
        last, blocking, last_occ_check = 0, False, 0.0
        try:
            while True:
                armed = (bool(self.user) or bool(self._live_hwnds())) and time.monotonic() <= self.until
                if armed and not self.hk_vk:  # only sessions that work take one: there are few
                    for vk in (0x87, 0x86, 0x84, 0x83, 0x82, 0x81, 0x80):  # F24, F23, F21..F17 (skip F22)
                        if _u32.RegisterHotKey(None, 0x5A00 + vk, 0x4000, vk):  # MOD_NOREPEAT, thread hotkey
                            self.hk_vk = vk
                            break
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
                d0 = self.desk() if callable(self.desk) else self.desk
                parked = bool(getattr(d0, "ghosts", None))  # between tasks: still notice a click on the taskbar
                wait_ms = ((15 if self.until == float("inf") else 50) if armed
                           else 50 if parked or self._stray or self._lent else 0xFFFFFFFF)
                _u32.MsgWaitForMultipleObjects(0, None, False, wait_ms, 0x04FF)  # QS_ALLINPUT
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
                if self._stray:
                    try:
                        self._check_stray(time.monotonic())
                    except Exception:
                        self._stray = None
                if self._lent and not self._busy:
                    self._busy = True
                    try:
                        self._check_lent(time.monotonic())
                    except Exception:
                        self._lent_end = self._lent_retry = time.monotonic() + 0.7
                    finally:
                        self._busy = False
                if parked and not armed and getattr(_u32, "GetAsyncKeyState", lambda _: 0)(0x01) & 0x8000:
                    self._note_click(time.monotonic())
                if armed and not self._busy:
                    now = time.monotonic()
                    pt = _W.POINT()
                    if _u32.GetCursorPos(ctypes.byref(pt)):
                        cur = (pt.x, pt.y)
                        if self._last_cursor is not None and cur != self._last_cursor:
                            self._cursor_moved = now
                        self._last_cursor = cur
                    if getattr(_u32, "GetAsyncKeyState", lambda _: 0)(0x01) & 0x8000:
                        self._note_click(now)
                    self._poll_switch_keys(now)
                    fg = _u32.GetForegroundWindow() or 0
                    if fg != last or (self._retry_t and now >= self._retry_t):
                        last, self._retry_t = fg, 0.0
                        self._busy = True
                        try:
                            self.check(fg)
                        except Exception:
                            pass
                        finally:
                            self._busy = False
                    if self.on_reveal and now - last_occ_check >= 0.15:
                        last_occ_check = now
                        d = self.desk() if callable(self.desk) else self.desk
                        if d:
                            glock = getattr(d, "_glock", None)
                            if callable(glock):
                                with glock():
                                    occ_g = tuple(getattr(d, "_occluded_ghosts", ()) or ())
                                    above_map = getattr(d, "_occluded_above", {}) or {}
                                    pairs = [(gh, tuple(above_map.get(gh) or ())) for gh in occ_g]
                            else:
                                occ_g = tuple(getattr(d, "_occluded_ghosts", ()) or ())
                                above_map = getattr(d, "_occluded_above", {}) or {}
                                pairs = [(gh, tuple(above_map.get(gh) or ())) for gh in occ_g]
                            for _gh, above in pairs:
                                if above and any(
                                    not getattr(_u32, "IsWindow", lambda _: 1)(x)
                                    or not getattr(_u32, "IsWindowVisible", lambda _: 1)(x)
                                    or getattr(_u32, "IsIconic", lambda _: 0)(x)
                                    for x in above
                                ):
                                    try:
                                        self.on_reveal(0)
                                    except Exception:
                                        pass
                                    break
        finally:
            if hook:
                _mu.UnhookWinEvent(hook)
            if min_hook:
                _mu.UnhookWinEvent(min_hook)
            if move_hook:
                _mu.UnhookWinEvent(move_hook)
            if self.hk_vk:
                _u32.UnregisterHotKey(None, 0x5A00 + self.hk_vk)
            if blocking:
                _u32.UnregisterHotKey(None, 0x5B85)
            if shell_win:
                _mu.DeregisterShellHookWindow(shell_win)
                _mu.DestroyWindow(shell_win)

    def _unflash(self, h):
        """Stop the taskbar flash of a window winhands drives (a refused self-activation), while the guard works."""
        if not h or time.monotonic() > self.until or (_root_owner(h) or h) not in self._live_hwnds():
            return
        fw = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), h, 0, 0, 0)  # FLASHW_STOP
        _mu.FlashWindowEx(ctypes.byref(fw))
        self.trace.append((round(time.monotonic(), 3), h, "stopped a taskbar flash"))


def _in_front(h):
    fg = _u32.GetForegroundWindow()
    return fg == h or _root_owner(fg) == h


def _may_take_front():
    """Raise ForegroundBlocked unless winhands may take the foreground now (see inputs.real_input_block)."""
    why = inputs.real_input_block(steal=True)  # never take the screen from the user's game / work unasked
    if why:
        raise inputs.ForegroundBlocked(why + inputs.BLOCK_HINT)


def _user_window(h):
    """A window the user has in front and would miss: not nothing, not the desktop or the taskbar, and not one that a
    session parked off-screen or minimized (each gave the front back to a different hidden window, and they fought)."""
    return (bool(h) and _u32.IsWindowVisible(h) and _class_name(h) not in SHELL_CLASSES and not _parked_far(h)
            and not getattr(_u32, "IsIconic", lambda _: 0)(h))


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


OPENER = """<!doctype html><meta charset="utf-8"><title>%(mark)s</title>
<button id="b">Open address</button> Page of winhands: it opens addresses in the background. You can close it.
<script>b.onclick = () => { const s = document.createElement("script"); s.src = "%(name)s.js?" + Date.now();
s.onload = () => { s.remove(); const a = document.createElement("a"); a.href = self.next; a.target = "_blank";
a.rel = "noopener noreferrer"; a.click(); }; document.head.append(s); };</script>"""
# "Untitled - Brave", and in Edge "Untitled and 1 more page - Personal: Microsoft Edge"
_UNTITLED = re.compile(r"(|sin título|untitled|about:blank|nueva pestaña|new tab)(\s+\S+ \d+ .*)?", re.I)


def _no_page_yet(title):
    title = re.sub(r" - (?:(?! - ).)*: (Microsoft\u200b? Edge)$", r" - \1", title)
    return bool(_UNTITLED.fullmatch(title.rsplit(" - ", 1)[0].strip()))



def _browser_command(h):
    """The command a browser window declares for its taskbar button: its own program and profile. '' when it has none."""
    try:
        from win32com.propsys import propsys, pscon
        cmd = propsys.SHGetPropertyStoreForWindow(h, propsys.IID_IPropertyStore).GetValue(
            pscon.PKEY_AppUserModel_RelaunchCommand).GetValue() or ""
    except Exception:
        return ""
    exe = re.match(r'"([^"]+)"|(\S+)', cmd)
    return cmd if exe and os.path.basename(exe[1] or exe[2]).lower() in BROWSERS else ""


def _private_window(ctl):
    """Is it an incognito / InPrivate window? True / False, or None when it cannot be told. It declares the same
    program and profile as a normal one; only the name of its root view says it, in any language:
    "Page - Google Chrome (incógnito)", "Page - Brave (Privado)", "Page - Microsoft Edge (InPrivate)"."""
    level = [ctl]
    try:
        for _ in range(4):
            for c in level:
                if (c.ClassName or "").endswith("BrowserRootView"):
                    name = re.sub(r"[\u200b-\u200f]", "", c.Name or "")
                    *_, before, last = ["", *name.rsplit(" - ", 2)]
                    brand = r"(Google Chrome|Chromium|Brave|Microsoft Edge|Vivaldi|Opera|Thorium)\b"
                    if not name:
                        return None
                    if re.match(brand + r".*\(.+\)$", last):
                        return True
                    # "Google Chrome - Ana (work)" is a profile; after an unknown brand it can be either
                    return None if last.endswith(")") and not re.match(brand, before) else False
            level = [k for c in level if c.ClassName != "Chrome_RenderWidgetHostHWND" for k in c.GetChildren()]
    except Exception:
        pass
    return None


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
        self._occluded_above = {}      # hwnd -> set of hwnds that were strictly above it when shielded
        self._awake_bg = set()         # non-minimized covered Chromium windows kept awake in-place by OcclusionKeeper
        self._dialog_owners = {}       # modal dialog hwnd -> owner hwnd (restored when dialog closes)
        self._driven_hwnds = set()     # plain ints of background windows targeted during this task (hook-thread safe)
        self.parker = DialogParker(self._park_dialog, self._fade_new, self._popup_moved)
        self.occlusion = OcclusionKeeper()
        self.on_first_ghost = None     # lazy callback invoked once on the first real ghost park (e.g. start watchdog)
        self._first_ghost_fired = False
        self.last_ghost_use = 0.0
        self.stop = lambda: None
        self.ct = dict(auto.ControlTypeNames)
        ia = _AutomationClient.instance().IUIAutomation
        cr, cr_g = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        cr_s, cr_gs = ia.CreateCacheRequest(), ia.CreateCacheRequest()
        for pid in (P_RID, P_RECT, P_TYPE, P_NAME, P_FOCUS, P_ENABLED, P_INVOKE,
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
                fg_root = (_root_owner(fg) or fg) if fg else 0
                if fg_root and h != fg_root:
                    self.__dict__.setdefault("_driven_hwnds", set()).add(h)
                owner = _root_owner(h)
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
        h = _popup_owner(h) or h
        if not h or not _u32.IsWindow(h) or _u32.IsIconic(h):
            return False
        if not (inputs.virtual and not inputs.consent
                and _class_name(h) == "Chrome_WidgetWin_1"
                and _exe(_pid(h)).lower() in BROWSERS
                and h != getattr(_u32, "GetForegroundWindow", lambda: 0)()):
            return False
        if _is_occluded(h, ghost=False):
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

    @staticmethod
    def _offscreen_slot(h, w):
        """Pick a non-overlapping off-screen X slot <= -16000 so concurrent sessions never stack ghosts."""
        occupied = []
        try:
            r = ctypes.wintypes.RECT()
            for x in _top_hwnds():
                if x == h:
                    continue
                if getattr(_u32, "GetWindowRect", lambda *a: 0)(x, ctypes.byref(r)) and r.left <= -10000:
                    occupied.append((r.left, r.right))
        except Exception:
            pass
        span = max(800, w)
        for gx in (-16000, -18400, -20800, -23200, -25600):
            if not any(gx < ox1 and gx + span > ox0 for ox0, ox1 in occupied):
                return gx
        return -16000

    def ensure_ghost(self, h):
        """Keep minimized (IsIconic) windows and 100%-covered Chromium browsers active off-screen with
        OcclusionKeeper:
        - Covered (non-minimized) Chromium parks atomically off-screen at its own non-overlapping slot
          (-16000 - k*2400, 0) via SetWindowPos (zero SW_SHOWNOACTIVATE flash, zero covering window, live
          PrintWindow at 145 FPS) and snaps back to its exact original coordinates the instant the covering
          window is moved, minimized, or closed (reveal_unoccluded).
        - Minimized Chromium parks off-screen at (-16000 - k*2400, 0) preserving work-area/rcNorm size.
        - Falls back to 1px uncovered edge-slot parking only when OcclusionKeeper is unavailable."""
        if not h or not _u32.IsWindow(h):
            return False
        main = _popup_owner(h)
        if main:
            return self.ensure_ghost(main)
        fire_first = None
        with self._glock():
            occ = self.__dict__.get("occlusion")
            if h in self.ghosts and not _u32.IsIconic(h):
                self.last_ghost_use = time.monotonic()
                if occ is not None and occ.active:
                    occ.poke()
                self._park_popups(h)
                return True
            iconic = bool(_u32.IsIconic(h))
            if not iconic and _parked_far(h) and (h in (self.__dict__.get("parked") or ())
                                                  or _root_owner(h) not in (0, h)):
                return False  # a dialog moved off-screen along with its owner (GA_ROOTOWNER): it goes back with it
            if not iconic and _parked_far(h):
                # Another session parked it: share it, keeping its real position (that session may leave first)
                wp0 = _journal_placement(h)
                if wp0 is None:
                    wp0 = _WP(ctypes.sizeof(_WP))
                    _u32.GetWindowPlacement(h, ctypes.byref(wp0))
                    wp0.showCmd = 2
                if occ is not None:
                    occ.acquire(pulse=False)
                if getattr(self, "parker", None):
                    self.parker.start()
                self.ghosts[h] = _sane_placement(wp0)
                self.last_ghost_use = time.monotonic()
                self._park_popups(h)
                return True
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
            else:
                self.__dict__.get("_awake_bg", set()).discard(h)
                shared = self.ghosts.get(h)
                if isinstance(shared, _WP) and h not in self.__dict__.get("_occluded_ghosts", ()):
                    shared.showCmd = 2  # the user minimized it since: that is how it goes back
                    self.ghosts[h] = shared  # also in the journal
            self.last_ghost_use = time.monotonic()
            occ_above = None
            if occluded_browser:
                try:
                    ths = _top_hwnds()
                    if h in ths:
                        occ_above = set(ths[:ths.index(h)])
                except Exception:
                    pass
            is_chrome = _class_name(h).startswith("Chrome_WidgetWin_")
            wp0 = self.ghosts.get(h)
            zoomed0 = bool(getattr(_u32, "IsZoomed", lambda _: 0)(h)) if occluded_browser else False
            if not isinstance(wp0, _WP):
                wp0 = _WP(ctypes.sizeof(_WP))
                _u32.GetWindowPlacement(h, ctypes.byref(wp0))
                if occluded_browser:
                    wp0.showCmd = 3 if zoomed0 else 1
                    if zoomed0:
                        wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
                _sane_placement(wp0)
            r0 = ctypes.wintypes.RECT()
            have_r0 = occluded_browser and bool(getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r0)))
            z_after = 1
            used_occ = False
            if is_chrome:
                _, _, vh = _virtual_edge()
                vx0, vy0, vx1, vy1 = _virtual_bounds()
                work = None
                if occluded_browser and have_r0:
                    w = max(800, min(r0.right - r0.left, max(1920, vx1 - vx0)))
                    h_px = max(600, r0.bottom - r0.top)
                else:
                    if wp0.flags & 2:
                        mon_from = getattr(_u32, "MonitorFromRect", None)
                        try:
                            work = _work_area(mon_from and mon_from(ctypes.byref(wp0.rcNorm), 2))
                        except Exception:
                            work = None
                    if work and work[2] - work[0] >= 800 and work[3] - work[1] >= 600:
                        w, h_px = work[2] - work[0], work[3] - work[1]
                    else:
                        w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
                        h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top, vh - 40)
                if occ is not None and occ.acquire(pulse=False):
                    gx, gy, z_after, uncovered, used_occ = self._offscreen_slot(h, w), 0, 1, True, True
                    if not occluded_browser and not (work and work[2] - work[0] >= 800 and work[3] - work[1] >= 600):
                        nw, nh = wp0.rcNorm.right - wp0.rcNorm.left, wp0.rcNorm.bottom - wp0.rcNorm.top
                        if nw >= 800 and nh >= 600:
                            w, h_px = nw, nh
                else:
                    gx, gy, z_after, uncovered = _pick_ghost_slot(w, h_px, h=h)
                    if occluded_browser and not uncovered:
                        return False  # every monitor edge is covered: leave in place for _pulse_wake
            else:
                w = max(1600, wp0.rcNorm.right - wp0.rcNorm.left)
                gx, gy = self._offscreen_slot(h, w), 0
                h_px = max(1000, wp0.rcNorm.bottom - wp0.rcNorm.top)
            if getattr(self, "parker", None):
                self.parker.start()  # before the owner shows/acts: its dialogs fade & park off-screen
            if h not in self.ghosts:
                self.ghosts[h] = wp0
            if occluded_browser:
                self.__dict__.get("_awake_bg", set()).discard(h)
                self.__dict__.setdefault("_occluded_ghosts", set()).add(h)
                if have_r0:
                    self.__dict__.setdefault("_occluded_rects", {})[h] = (r0.left, r0.top, r0.right, r0.bottom)
                if occ_above is not None:
                    self.__dict__.setdefault("_occluded_above", {})[h] = occ_above
            try:
                _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)   # DWMWA_TRANSITIONS_FORCEDISABLED
            except Exception:
                pass
            if occluded_browser:
                if used_occ:
                    # Atomic off-screen move behind HWND_BOTTOM (no SW_SHOWNOACTIVATE flash over covering window)
                    if zoomed0:
                        style = getattr(_u32, "GetWindowLongW", lambda *a: 0)(h, -16)
                        getattr(_u32, "SetWindowLongW", lambda *a: 0)(h, -16, style & ~0x01000000)
                    _u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010 | (0x0020 if zoomed0 else 0))
                    inputs.fake_active.discard(h)
                    occ.acquire(pulse=True, follow_ms=100)
                    time.sleep(0.08)
                else:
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
                    _u32.SetWindowPos(h, 1, gx, gy, w, h_px, 0x0010)
                else:
                    _slot_behind(h, z_after, gx, gy, w, h_px, 0x0010)
                inputs.fake_active.discard(h)
                if used_occ:
                    time.sleep(0.05)  # let Chromium re-register WinEvent hooks if all browser windows were iconic
                    occ.acquire(pulse=True, follow_ms=100)
                    time.sleep(0.06)
                else:
                    time.sleep(0.03)
            self._park_popups(h)
            cb = self.__dict__.get("on_first_ghost")
            if cb and not self.__dict__.get("_first_ghost_fired"):
                self._first_ghost_fired = True
                fire_first = cb
        if fire_first:
            try:
                fire_first()
            except Exception:
                pass
        return True

    def unghost(self, h, minimize=True, activate=None):
        """Restore a ghost window to its exact original WINDOWPLACEMENT.
        - Originally-minimized ghosts: re-minimized when minimize=True, restored on screen when minimize=False.
        - Occlusion-shielded (originally visible) browsers: put back to their original maximized/normal
          placement behind the foreground window when minimize=True or activate=False (zero focus steal,
          never unexpectedly minimized); activated on screen when minimize=False and activate is not False."""
        with self._glock():
            if self._put_back(h, minimize, activate) == "shared":
                self._leave_popups(h)
                return
            self._unpark(h)  # after its window: while that one is off-screen the watchdog sends its bubbles away again

    def _put_back(self, h, minimize, activate):
        with self._glock():
            self.__dict__.get("_awake_bg", set()).discard(h)
            wp0 = self.ghosts.pop(h, None)
            # parked by another session that found it open behind other windows: this one, the last to leave, puts it
            # back there. It was minimized instead, and the user found their window gone.
            shared_open = minimize and isinstance(wp0, _WP) and wp0.showCmd in (1, 3)
            was_occ = h in self.__dict__.get("_occluded_ghosts", ()) or shared_open
            if was_occ:
                self.__dict__.get("_occluded_ghosts", set()).discard(h)
            orig_rect = self.__dict__.get("_occluded_rects", {}).pop(h, None)
            self.__dict__.get("_occluded_above", {}).pop(h, None)
            inputs.fake_active.discard(h)
            if not self.ghosts and not self.__dict__.get("_awake_bg"):
                if getattr(self, "parker", None):
                    self.parker.stop()
                occ = self.__dict__.get("occlusion")
                if occ is not None and occ.active:
                    occ.release()
            if wp0 is None or not _u32.IsWindow(h):
                return
            if not isinstance(wp0, _WP):
                return
            if minimize and self._other_session(h):
                return "shared"  # another live winhands session is actively using this window: do not restore/minimize under it
            if minimize and getattr(_u32, "GetForegroundWindow", lambda: 0)() == h and self._seen(h):
                return  # the user brought it back (through another session's guard) and is looking at it
            wp = _WP(ctypes.sizeof(_WP), wp0.flags, wp0.showCmd, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
            if was_occ:
                was_zoomed = bool((wp0.flags & 2) or wp0.showCmd == 3)
                if was_zoomed and not orig_rect:  # another session parked it: only that one saw its rect
                    orig_rect = _zoomed_rect(wp0.rcNorm)
                fg = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                # minimize=True (done()/release_ghosts()) MUST ALWAYS slot behind the user's window, even if h
                # momentarily stole focus; only reveal_unoccluded(minimize=False, activate=False) respects fg==h.
                if minimize or (activate is False and fg != h):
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
                    _slot_behind(h, after, 0, 0, 0, 0, 0x0013)  # place behind `after` BEFORE moving back on-screen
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
                    if fg and fg != h and getattr(_u32, "GetForegroundWindow", lambda: 0)() == h and _user_window(fg):
                        _give_foreground(fg)
                else:
                    # Active summon OR Windows already gave foreground focus to `h`: restore cleanly without slotting behind.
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

    @staticmethod
    def _seen(h):
        """True when window `h` is on the user's screen."""
        r = ctypes.wintypes.RECT()
        if not getattr(_u32, "GetWindowRect", lambda *a: 0)(h, ctypes.byref(r)) or _u32.IsIconic(h):
            return False
        return not _is_parked_rect(r, h) and _on_screen((r.left, r.top, r.right, r.bottom))

    def show_on_screen(self, h):
        """The user picked `h`: make sure it really is on their screen and in front, whoever parked it."""
        seen = False
        for wait in (0.0, 0.12, 0.25):  # a minimize or Chromium's own resize may still be on its way
            time.sleep(wait)
            if not _u32.IsWindow(h) or (seen and _u32.IsIconic(h)):
                return False  # closed, or the user already minimized it again
            if self._seen(h):
                seen = True
                continue
            wp = _journal_placement(h)
            if wp is None:
                wp = _WP(ctypes.sizeof(_WP))
                _u32.GetWindowPlacement(h, ctypes.byref(wp))
            _sane_placement(wp)
            wp.showCmd = 3 if (wp.flags & 2 or wp.showCmd == 3) else 9  # SW_SHOWMAXIMIZED else SW_RESTORE
            _u32.SetWindowPlacement(h, ctypes.byref(wp))
        if _u32.GetForegroundWindow() != h and inputs.user_idle() < 3:
            _give_foreground(h)
        return self._seen(h)

    def picked_slivers(self):
        """Parked windows that show only a sliver at the corner of a monitor: Windows and Chromium move them there when
        they restore them. -> the one in front, when the user opened it and wants to see it. The others go off-screen
        again. One that activated itself is left to the guard, which gives the front back."""
        picked = []
        with self._glock():
            fg = _u32.GetForegroundWindow()
            if not fg:
                return picked  # the front is changing hands, maybe to one of these: look the next time
            front = _root_owner(fg) or fg
            for h in list(self.ghosts):
                if not _is_stray(h):
                    continue
                if h == front:
                    if inputs.user_idle() < 3 or _told_picked(h):  # (it is looked at every 2 s)
                        picked.append(h)
                    continue
                r = ctypes.wintypes.RECT()
                _u32.GetWindowRect(h, ctypes.byref(r))
                _u32.SetWindowPos(h, 1, self._offscreen_slot(h, r.right - r.left), 0, 0, 0, 0x0011)  # NOSIZE|NOACTIVATE
        return picked

    def reveal_unoccluded(self, _hwnd=0):
        """Called when the user minimizes/moves/closes their covering front window: restore any occlusion-shielded
        browser whose original screen rect is no longer 100% covered by the windows that were originally above it."""
        with self._glock():
            above_map = self.__dict__.get("_occluded_above", {})
            for gh in list(self.__dict__.get("_occluded_ghosts", ())):
                orig = self.__dict__.get("_occluded_rects", {}).get(gh)
                above = above_map.get(gh)
                if orig:
                    wp0 = getattr(self, "ghosts", {}).get(gh)
                    zoomed = isinstance(wp0, _WP) and bool(wp0.flags & 2 or wp0.showCmd == 3)
                    orig = _chromium_box(orig, zoomed)
                if not orig:
                    covered = False
                elif above is not None:
                    try:
                        covered = _rect_covered(orig, only=above)
                    except TypeError:
                        covered = _rect_covered(orig, target_hwnd=gh)
                else:
                    covered = _rect_covered(orig, target_hwnd=gh)
                if not covered:
                    self.unghost(gh, minimize=False, activate=False)
                elif above is not None:
                    # Prune closed/hidden/minimized windows so FocusGuard._loop never spin-fires on_reveal(0)
                    above_map[gh] = {
                        x for x in above
                        if getattr(_u32, "IsWindow", lambda _: 1)(x)
                        and getattr(_u32, "IsWindowVisible", lambda _: 1)(x)
                        and not getattr(_u32, "IsIconic", lambda _: 0)(x)
                    }

    def _fade_new(self, h):
        """A window was just created: if a parked or background-driven window owns it (a dialog on its way: Guardar
        como, a message box), make it fully transparent until it is parked off-screen, so the user never sees a frame."""
        owner = _root_owner(h)
        in_ghost = owner in self.ghosts
        in_bg = owner in self.__dict__.get("_awake_bg", ())
        if not owner or owner == h or not (in_ghost or in_bg):
            return
        if in_bg and not in_ghost and owner == getattr(_u32, "GetForegroundWindow", lambda: 0)():
            return
        if _u32.GetAncestor(h, 1) != _u32.GetDesktopWindow():  # GA_PARENT: top-level windows only
            return
        if in_ghost and _popup_owner(h):
            self._park(h)  # created where it will show, some 10 ms before: moved now, the user sees no frame of it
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
        """A window just showed: if it is a dialog of a parked/background window, move it off-screen.
        Either way a window faded at creation is made visible again (off-screen if parked)."""
        try:
            self._park(h)
        finally:
            self._unfade(h)

    def _park(self, h):
        owner = _root_owner(h)  # GA_ROOTOWNER: a confirm box owned by a file dialog counts too
        in_ghost = owner in self.ghosts
        in_bg = owner in self.__dict__.get("_awake_bg", ())
        if not owner or owner == h or not (in_ghost or in_bg):
            return
        if in_bg and not in_ghost and owner == getattr(_u32, "GetForegroundWindow", lambda: 0)():
            return  # user brought the browser to the front: let its dialog show on screen
        if _class_name(h) != "#32770" and _u32.IsWindowEnabled(owner):
            if _popup_owner(h):
                self._park_popup(h, owner, in_ghost)
            return  # tool windows of other apps stay: only Win32 dialogs and windows that block their owner
        r, o = ctypes.wintypes.RECT(), ctypes.wintypes.RECT()
        if not _u32.GetWindowRect(h, ctypes.byref(r)) or _is_parked_rect(r, h):
            return
        if not _u32.GetWindowRect(owner, ctypes.byref(o)):
            return
        with self._park_lock:
            self.parked.setdefault(h, (owner, r.left, r.top))
        if in_bg and not in_ghost:
            tx, ty = -15940, 60  # owner is on-screen behind user's foreground window: park dialog completely off-screen
        else:
            if o.left >= _virtual_edge()[0] - 2:
                try:
                    _dwm.DwmSetWindowAttribute(h, 13, ctypes.byref(ctypes.c_int(1)), 4)
                except Exception:
                    pass
            tx, ty = o.left + 60, o.top + 60
        _u32.SetWindowPos(h, 0, tx, ty, 0, 0, 0x0015)  # SWP_NOSIZE|NOZORDER|NOACTIVATE

    def _park_popup(self, h, owner, in_ghost):
        """A bubble, menu or tooltip of a browser winhands works on. Chromium shows them on a visible monitor even when
        their window is off-screen: move it over its window. A browser that is on screen, behind the user's window,
        keeps them, behind the user's window too."""
        r, o = ctypes.wintypes.RECT(), ctypes.wintypes.RECT()
        if not _u32.GetWindowRect(h, ctypes.byref(r)) or r.right <= r.left:
            return
        if not in_ghost:
            fg = _u32.GetForegroundWindow()
            if (fg and (_root_owner(fg) or fg) != owner and _user_window(fg)
                    and _u32.GetWindowRect(fg, ctypes.byref(o))
                    and r.left < o.right and r.right > o.left and r.top < o.bottom and r.bottom > o.top):
                _slot_behind(h, fg, 0, 0, 0, 0, 0x4013)  # ASYNCWINDOWPOS|NOSIZE|NOMOVE|NOACTIVATE
            return
        if _is_parked_rect(r, h) or not _u32.GetWindowRect(owner, ctypes.byref(o)) or not _is_parked_rect(o, owner):
            return
        now = time.monotonic()
        with self._park_lock:
            moves = self.__dict__.setdefault("_popup_moves", {})
            if len(moves) > 40:
                for x in [x for x in moves if not _u32.IsWindow(x)]:
                    moves.pop(x, None)
                    self.parked.pop(x, None)
            t0, count = moves.get(h, (now, 0))
            t0, count = (t0, count + 1) if now - t0 < 2 else (now, 1)
            moves[h] = (t0, count)
            if count > 12:
                return  # the app insists: do not fight it forever
            self.parked[h] = (owner, r.left, r.top)
        ax, ay, _, _ = _screen_area((r.left, r.top, r.right, r.bottom))
        # same place inside its window as it had on the monitor, so a menu and its submenu do not overlap
        dx = min(max(r.left - ax, 0), max(0, (o.right - o.left) - (r.right - r.left)))
        dy = min(max(r.top - ay, 0), max(0, (o.bottom - o.top) - (r.bottom - r.top)))
        # NOSENDCHANGING|NOSIZE|NOZORDER|NOACTIVATE. Without NOSENDCHANGING (or with ASYNCWINDOWPOS) the move waits for
        # the browser's thread, busy painting that very menu: the user saw it for up to 76 ms
        _u32.SetWindowPos(h, 0, o.left + dx, o.top + dy, 0, 0, 0x0415)
        if owner not in self.ghosts:
            self._unpark(owner)  # the user picked its window meanwhile

    def _popup_moved(self, h):
        """A window of a watched browser moved (hook thread; the browser reports many of these: quick way out)."""
        if self.ghosts and _popup_owner(h) in self.ghosts:
            self._park(h)

    def _park_popups(self, owner):
        """Popups that were already showing when `owner` was parked (the hook only hears the new ones)."""
        parker = getattr(self, "parker", None)
        if not parker or not hasattr(parker, "watch"):
            return
        try:
            parker.watch(_pid(owner))
            for x in _owned(owner):
                if _u32.IsWindowVisible(x) and _popup_owner(x):
                    self._park(x)
        except Exception:
            pass  # best effort: the page can be worked on anyway

    def _is_ghost(self, h):
        """Parked window, or a popup of one (it is off-screen with it)."""
        return h in self.ghosts or _popup_owner(h) in self.ghosts

    def _leave_popups(self, owner):
        """`owner` stays parked for another session: that one puts back the popups this one moved."""
        if not getattr(self, "parked", None):
            return
        with self._park_lock:
            mine = [(d, x, y) for d, (o, x, y) in self.parked.items() if o == owner]
            for d, x, y in mine:
                self.parked.pop(d, None)
        for d, x, y in mine:
            if _u32.IsWindow(d) and not _mu.GetPropW(d, watchdog.FROM):
                _mu.SetPropW(d, watchdog.FROM, watchdog.pack(x, y))

    def _unpark(self, owner):
        """Put the dialogs of `owner` back where Windows had placed them (the owner leaves the parking)."""
        moved = _moved_popups(owner)  # popups the watchdog moved before this process heard of them
        if not getattr(self, "parked", None) and not moved:
            return
        with self._park_lock:
            mine = [(d, x, y) for d, (o, x, y) in self.parked.items() if o == owner or not _u32.IsWindow(d)]
            for d, _, _ in mine:
                self.parked.pop(d, None)
                moved.pop(d, None)
        mine += [(d, x, y) for d, (x, y) in moved.items()]
        for d, x, y in mine:
            if _u32.IsWindow(d):
                try:
                    _dwm.DwmSetWindowAttribute(d, 13, ctypes.byref(ctypes.c_int(0)), 4)
                except Exception:
                    pass
                _u32.SetWindowPos(d, 0, x, y, 0, 0, 0x0015)

    def check_ghosts(self):
        """Prune closed windows from ghosts, Registry, and per-window caches."""
        with self._glock():
            awake = self.__dict__.get("_awake_bg")
            had_bg = bool(self.ghosts or awake)
            for h in list(self.ghosts):
                if not _u32.IsWindow(h):
                    self.ghosts.pop(h, None)
                    self.__dict__.get("_occluded_ghosts", set()).discard(h)
                    self.__dict__.get("_occluded_rects", {}).pop(h, None)
                    self.__dict__.get("_occluded_above", {}).pop(h, None)
            if awake:
                for h in list(awake):
                    if not _u32.IsWindow(h):
                        awake.discard(h)
            if had_bg and not self.ghosts and not awake:
                if getattr(self, "parker", None):
                    self.parker.stop()
                occ = self.__dict__.get("occlusion")
                if occ is not None and occ.active:
                    occ.release()
        reg = self.__dict__.get("reg")
        flat = self.__dict__.get("flat")
        last = self.__dict__.get("last")
        canvas = self.__dict__.get("canvas")
        dlg_owners = self.__dict__.get("_dialog_owners")
        tracked = set()
        if reg is not None:
            tracked |= set(reg.current) | set(reg.snap)
        for cache in (flat, last, canvas):
            if isinstance(cache, dict):
                tracked |= set(cache)
        if isinstance(dlg_owners, dict):
            tracked |= set(dlg_owners)
        cur_win = self.__dict__.get("_win_hwnd", 0)
        cur_alive = bool(cur_win and self._alive(self.win))
        dead = [h for h in tracked if isinstance(h, int) and not (cur_alive and h == cur_win) and not _u32.IsWindow(h)]
        if not dead:
            return
        for h in dead:
            if reg is not None:
                reg.drop(h)
            if isinstance(flat, dict):
                flat.pop(h, None)
            if isinstance(last, dict):
                last.pop(h, None)
            if isinstance(canvas, dict):
                canvas.pop(h, None)
            if isinstance(dlg_owners, dict) and h in dlg_owners:
                owner = dlg_owners[h]
                if not (h == cur_win and owner and _u32.IsWindow(owner)):
                    dlg_owners.pop(h, None)
        if isinstance(dlg_owners, dict):
            dead_set = set(dead)
            for k in [k for k, v in dlg_owners.items() if v in dead_set]:
                dlg_owners.pop(k, None)

    def release_idle(self, idle):
        """Parked windows stay parked between the steps of a task: re-minimizing and restoring a browser on every
        step made Chromium re-activate itself over the user's window. They go back once the agent has not used
        them for `idle` seconds (done() releases them at once)."""
        with self._glock():
            if self.has_bg_state() and time.monotonic() - self.last_ghost_use > idle:
                self.release_ghosts()
                self.unlock_windows(clear_claims=True)
                return True
            return False

    def release_ghosts(self):
        """Restore all ghosted windows back to their original WINDOWPLACEMENT and release OcclusionKeeper. A window
        that fails does not leave the others away: it stays parked for the next try. -> those windows."""
        failed = []
        try:
            locks = self.__dict__.get("locks")
            skip = {h for h in list(inputs.fake_active) if self._other_session(h)} if locks is not None else ()
            inputs.release_page_focus(skip=skip, sync=locks is not None)
        except Exception:
            pass  # the windows go back all the same
        self.__dict__.get("_driven_hwnds", set()).clear()
        with self._glock():
            awake = self.__dict__.get("_awake_bg")
            if awake:
                for h in list(awake):
                    awake.discard(h)
                    try:
                        self._unpark(h)
                    except Exception:
                        pass  # only its dialogs: the window itself never left its place
            for h in list(self.ghosts):
                known = [(k, x[h]) for k in ("ghosts", "_occluded_rects", "_occluded_above")
                         if h in (x := self.__dict__.get(k) or {})]
                covered = h in self.__dict__.get("_occluded_ghosts", ())
                try:
                    self.unghost(h, minimize=True)
                except Exception:
                    failed.append(h)
                    for k, v in known:  # unghost() forgets the window before it moves it
                        self.__dict__[k].setdefault(h, v)
                    if covered:
                        self._occluded_ghosts.add(h)
            if not self.ghosts and getattr(self, "parker", None):
                self.parker.stop()
            occ = self.__dict__.get("occlusion")
            if occ is not None:
                occ.release()
            if failed:
                self.last_ghost_use = time.monotonic()  # release_idle() tries again, not at once
                if getattr(self, "parker", None):
                    self.parker.start()
        return failed

    def _back_minimized(self, h):
        """Parked window h will go back minimized, also one that was found open."""
        if h in self.__dict__.get("_occluded_ghosts", ()):
            self._occluded_ghosts.discard(h)
            self.__dict__.get("_occluded_rects", {}).pop(h, None)
            self.__dict__.get("_occluded_above", {}).pop(h, None)
        wp0 = self.ghosts.get(h)
        if isinstance(wp0, _WP) and wp0.showCmd != 2:  # also one that another session found open
            if wp0.showCmd == 3:
                wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
            wp0.showCmd = 2
            self.ghosts[h] = wp0

    def put_away(self, h):
        """The user minimized parked window h and no task needs it: it stays minimized, and opens in its place."""
        with self._glock():
            if h in self.ghosts:
                self._back_minimized(h)
                self.unghost(h, minimize=True)

    def minimize(self, target=None):
        """Put a window into background Ghost Mode (minimized/invisible to the user, active for winhands)."""
        self.acted = True
        if target is None:
            self._target_there()
        w = self.resolve(target)
        h = w.NativeWindowHandle
        with self._glock():
            self._back_minimized(h)
            if h not in self.ghosts:
                if not _u32.IsIconic(h):
                    wp0 = _WP(ctypes.sizeof(_WP))
                    _u32.GetWindowPlacement(h, ctypes.byref(wp0))
                    if _u32.IsZoomed(h):
                        wp0.flags |= 2  # WPF_RESTORETOMAXIMIZED
                    wp0.showCmd = 2     # SW_SHOWMINIMIZED
                    self.ghosts[h] = _sane_placement(wp0)
                    try:
                        _dwm.DwmSetWindowAttribute(h, 3, ctypes.byref(ctypes.c_int(1)), 4)
                    except Exception:
                        pass
                    self._mark_internal_min(h)
                    # SW_MINIMIZE hands the foreground to the next window; SW_SHOWMINNOACTIVE leaves the user's alone
                    _u32.ShowWindow(h, 6 if getattr(_u32, "GetForegroundWindow", lambda: h)() == h else 7)
                self.ensure_ghost(h)
        self.win = w
        return f'{w.Name} (minimized/background)'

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
        for h in _top_hwnds():
            if h not in self.hidden and (_title(h) or _modal(h)):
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

    def deny_window(self, h):
        """For input that names no element, only a point or a handle: refuse a denylisted window."""
        nm = _title(_u32.GetAncestor(h, 2) or h)  # GA_ROOT
        if any(d in nm.lower() for d in self.deny):
            raise PermissionError(f"window {nm!r} is on the denylist: nothing was sent to it")

    def deny_region(self, region=None):
        """For a capture of the screen, which shows whatever is there: refuse one with a denylisted window in view."""
        x0, y0, x1, y1 = region or _virtual_bounds()
        for h in _top_hwnds():
            nm = _title(h)
            if not any(d in nm.lower() for d in self.deny) or _u32.IsIconic(h):
                continue
            r = ctypes.wintypes.RECT()
            if not _frame_rect(h, r):  # (without the invisible border, which reaches the next monitor)
                continue
            seen = (max(x0, r.left), max(y0, r.top), min(x1, r.right), min(y1, r.bottom))
            if _is_cloaked(h) or not _in_sight(h, seen):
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
            ws = [self._window(h) for h in _enum_titles(t) if h not in self.hidden]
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
            owner = self._live_owner()
            w = self._window(owner) if owner else None
            if w:
                self.win = w  # from now on the owner is the target: the next step must not look for the dialog again
            else:
                fg_ctl = self.auto.GetForegroundControl()
                w = fg_ctl.GetTopLevelControl() if fg_ctl else None
                if not w:
                    fg = _u32.GetForegroundWindow()
                    w = self._window(fg) if fg else next(iter(self._wins().values()), None)
                    if not w:
                        raise LookupError("no foreground window found; specify target")
        self._guard(w)
        self.lock_window(w.NativeWindowHandle)
        self.ensure_ghost(w.NativeWindowHandle)  # first: a minimized/occluded owner hides its dialogs until parked
        redirected = False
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
            redirected = True
        if redirected:
            self._guard(w)
            self.lock_window(w.NativeWindowHandle)
            self.ensure_ghost(w.NativeWindowHandle)
        return w

    def target_closed(self):
        """The target window was closed and nothing took its place: resolve() would answer the window in front."""
        dead = self.__dict__.get("_win_hwnd", 0)
        return bool(dead and not _u32.IsWindow(dead))

    def _target_lost(self):
        """In the background, the target window was closed and it was not a dialog, which goes on in its owner."""
        return bool(inputs.virtual and self.input_lost())

    def _live_owner(self):
        """The open window that a closed target dialog belonged to, else 0."""
        owner = self.__dict__.get("_dialog_owners", {}).get(self.__dict__.get("_win_hwnd", 0), 0)
        return owner if owner and _u32.IsWindow(owner) and not self._claimed(owner) else 0  # not another session's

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
        return {"title": w.Name or "", "hwnd": w.NativeWindowHandle, "exe": _exe(w.ProcessId)}

    def target_info(self):
        return self._info(self.win) if self._alive(self.win) else None

    def foreground_info(self):
        """Top-level window that has the keyboard focus right now (where keys really land)."""
        fg = _u32.GetForegroundWindow()
        targeted = self._alive(self.win) and self.win.NativeWindowHandle == fg
        h = fg if targeted else _root_owner(fg)  # GA_ROOTOWNER: an untargeted dialog counts as its owner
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
            if i:
                self._enter_asks(i["hwnd"], i["exe"], i["title"])

    @staticmethod
    def _enter_asks(h, exe, title):
        if _class_name(h) != "#32770" and is_chat(exe, title):
            raise GuardBlocked(f"Enter would go to chat app {title!r} ({exe}): "
                               "ask the user, then run(..., confirm=True)")

    def enter_guard(self, h):
        """_chat_guard for the helpers that send keys to a window without naming an element (press, vkey, vtext...)."""
        if h and not self.confirmed:
            h = _u32.GetAncestor(h, 2) or h  # GA_ROOT
            self._enter_asks(h, _exe(_pid(h)), _title(h))

    def _break_guard(self, text, w=None, real=False):
        """A line break that is typed is an Enter: in a chat app it sends what came before it."""
        if "\n" in text or "\r" in text:
            self._chat_guard(w, real=real)

    def _risky_guard(self, rec):
        if risky(rec["name"]) and rec.get("role") not in NON_RISKY_CLICK_ROLES and not self.confirmed:
            raise GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")

    def windows(self):
        """Top-level windows: hwnd, title, exe, bounds, state (pure Win32, zero COM calls)."""
        self.check_ghosts()
        fg, out = _u32.GetForegroundWindow(), []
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
            for h in _top_hwnds():
                if h in hidden:
                    continue
                nm = _title(h)
                if not nm:
                    continue
                if not _u32.GetWindowRect(h, ctypes.byref(r)):
                    continue
                rows.append((h, nm, (r.left, r.top, r.right, r.bottom)))
        listed, popups = {row[0] for row in rows}, {}
        for h, nm, _ in rows:
            main = _popup_owner(h)
            if main in listed:  # a browser's bubble is part of its window, not one more window
                popups.setdefault(main, []).append((h, nm))
        bubbles = {h for own in popups.values() for h, _ in own}
        for h, nm, (rl, rt, rr, rb) in rows:
            if h in bubbles:
                continue
            st = ("background (ghost)" if h in occ
                  else "min (ghost)" if h in self.ghosts else "min" if _u32.IsIconic(h)
                  else "max" if _u32.IsZoomed(h) else "normal")
            other = self._other_session(h)
            peer = (f' [{"busy" if other["state"] == "busy" else "in use by"} pid={other["pid"]}]' if other else "")
            out.append(f'hwnd={h} "{_clip(nm)}" exe={_exe(_pid(h))} '
                       f'[{rl},{rt},{rr},{rb}] {st}{" foreground" if h == fg else ""}{peer}'
                       + "".join(f' popup: hwnd={p} "{_clip(t)}"' for p, t in popups.get(h, ())))
        return "\n".join(out)

    def mark(self):
        self.acted = False
        self._run_consent = bool(inputs.consent)
        self.before = set(_top_hwnds()) - self.hidden
        self._seen_at_mark = frozenset(self.before)

    def _popups(self, w):
        """Owned dialogs and same-process menus shown as separate top-level windows (fast Win32 filter)."""
        h, pid, out = w.NativeWindowHandle, _pid(w.NativeWindowHandle), []
        for ph in _top_hwnds():
            if ph != h and ph not in self.hidden and not _modal(ph):
                if _root_owner(ph) == h or (_pid(ph) == pid and _class_name(ph) == "#32768"):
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
        try:
            r = e.CachedBoundingRectangle
            rect = (r.left, r.top, r.right, r.bottom)
        except Exception:
            rect = (0, 0, 0, 0)
        v = lambda pid, d=None: self._v(e, pid, d)
        exp_ok, tog_ok, sel_ok = bool(v(P_EXPAND_OK, False)), bool(v(P_TOGGLE_OK, False)), bool(v(P_SEL_OK, False))
        exp = v(P_EXPAND) if exp_ok else None
        tog = v(P_TOGGLE) if tog_ok else None
        sel = v(P_SELECTED) if sel_ok else None
        val = v(P_VALUE, "") if v(P_VALUE_OK, False) else ""
        rid = v(P_RID, None)
        try:
            ct_id = e.CachedControlType
        except Exception:
            ct_id = v(P_TYPE, 0)
        try:
            name = e.CachedName or ""
        except Exception:
            name = str(v(P_NAME, "") or "")
        try:
            focused = bool(e.CachedHasKeyboardFocus)
        except Exception:
            focused = bool(v(P_FOCUS, False))
        try:
            enabled = bool(e.CachedIsEnabled)
        except Exception:
            enabled = bool(v(P_ENABLED, True))
        return {"rid": tuple(rid) if rid else (id(e),),
                "role": role_name(self.ct.get(ct_id, "CustomControl")),
                "name": name, "value": str(val or ""),
                "rect": rect, "focused": focused,
                "enabled": enabled, "selected": bool(sel) if sel is not None else None,
                "checked": {0: "off", 1: "on", 2: "mixed"}.get(tog),
                "expanded": {0: False, 1: True, 2: True}.get(exp),
                "settable": bool(v(P_VALUE_OK, False)) and not v(P_READONLY, True),
                "scrollable": bool(v(P_SCROLL_OK, False)), "invoke": bool(v(P_INVOKE, False)),
                "sel_ok": sel_ok, "toggle_ok": tog_ok, "expand_ok": exp_ok,
                "legacy": bool(v(P_LEGACY_OK, False)),
                "el": e, "children": []}

    def _walk(self, e):
        n = self._node(e)
        try:
            kids = e.GetCachedChildren()
        except Exception as err:
            if type(err).__name__ == "COMError":
                return n
            raise
        if kids:
            out = []
            for i in range(kids.Length):
                try:
                    out.append(self._walk(kids.GetElement(i)))
                except Exception as err:
                    if type(err).__name__ == "COMError":
                        continue
                    raise
            n["children"] = out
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
        h = w.NativeWindowHandle
        use_g = ghost or self._is_ghost(h) or h in self.__dict__.get("_awake_bg", ())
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
        g = self._is_ghost(h)
        main = self._tree(w, g)
        if self._wake_page(h, main):
            for delay in (0.05, 0.08, 0.12, 0.15):
                time.sleep(delay)
                main = self._tree(w, g)
                if not _needs_wake(main):
                    break
            if _needs_wake(main) and not g and h in self.__dict__.get("_awake_bg", ()):
                # OOPIF UIA still collapsed after OcclusionKeeper cycle: run one non-topmost edge-peek / frame flush
                self._pulse_wake(h, hold=0.24, allow_occ=False)
                for delay in (0.06, 0.10):
                    time.sleep(delay)
                    main = self._tree(w, g)
                    if not _needs_wake(main):
                        break
            if _needs_wake(main):
                # Still blank (e.g. OAuth popup / slow SPA still loading over network): allow future wake after cooldown
                self.__dict__.get("woken", {}).pop((h, _title(h)), None)
            else:
                self.__dict__.setdefault("_refilled", set()).update(k for k in self.__dict__.get("woken", ()) if k[0] == h)
        else:
            dirty = self.__dict__.get("_occ_dirty")
            if dirty and h in dirty and _class_name(h) == "Chrome_WidgetWin_1":
                occ = self.__dict__.get("occlusion")
                if occ is not None and occ.active and (g or h in self.__dict__.get("_awake_bg", ())):
                    dirty.discard(h)
                    if hasattr(occ, "cycle"):
                        if occ.cycle(gap_ms=45, follow_ms=100) is not False:
                            time.sleep(0.09)
                            main = self._tree(w, g)
                    else:
                        occ.poke()
                elif _is_occluded(h, ghost=g):
                    dirty.discard(h)
                    self._pulse_wake(h)
                    for delay in (0.04, 0.06, 0.08):
                        time.sleep(delay)
                        main = self._tree(w, g)
                        if not _needs_wake(main):
                            break
        trees = [main]
        for p in self._popups(w):
            t = self._tree(p, g)
            if _popup_owner(p.NativeWindowHandle):
                for n in all_nodes(t):
                    n["popup"] = p.NativeWindowHandle
            trees.append(t)
        for t in trees:
            self._annotate_clip(t)
        flat = [n for t in trees for n in all_nodes(t)]
        if _class_name(h) == "Chrome_WidgetWin_1":
            docs = _top_docs(main)
            if docs:  # the browser's own buttons ("Cerrar", "Volver") must not pass for the page's
                page = {id(n) for doc in docs for n in all_nodes(doc)}
                for n in all_nodes(main):
                    n["frame"] = id(n) not in page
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
        for ch in (*node.get("children", ()), *node.get("inner", ()), *node.get("overflow", ())):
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
        """Prepare a window for PrintWindow / OCR: keeps background/minimized windows awake and flushes dirty
        occluded Chromium windows so screenshots never return stale frames."""
        self.lock_window(h)
        res = self.ensure_ghost(h)
        dirty = self.__dict__.get("_occ_dirty")
        if dirty and h in dirty and _class_name(h) == "Chrome_WidgetWin_1":
            occ = self.__dict__.get("occlusion")
            if occ is not None and occ.active and (h in self.ghosts or h in self.__dict__.get("_awake_bg", ())):
                dirty.discard(h)
                if hasattr(occ, "cycle"):
                    if occ.cycle(gap_ms=45, follow_ms=100) is not False:
                        time.sleep(0.09)
                else:
                    occ.poke()
            elif _is_occluded(h, ghost=h in self.ghosts):
                dirty.discard(h)
                self._pulse_wake(h)
                time.sleep(0.06)
        return res

    def _pulse_wake(self, h, hold=0.24, allow_occ=True):
        """Zero-focus-steal visibility wake to flush an occluded Chromium window's Blink/OOPIF UIA tree.
        Prefers OcclusionKeeper (cycle HIDE->SHOW if already awake, else acquire SHOW: zero window movement).
        Falls back to 1px virtual-edge peek (or in-place SWP_FRAMECHANGED when OcclusionKeeper is active on a
        single monitor) and min/restore only when OcclusionKeeper is absent."""
        occ = self.__dict__.get("occlusion")
        if allow_occ and occ is not None:
            if occ.active and hasattr(occ, "cycle"):
                if occ.cycle(gap_ms=45, follow_ms=100):
                    self.last_ghost_use = time.monotonic()
                    time.sleep(max(0.08, min(hold, 0.16)))
                    return
            elif occ.acquire(pulse=True, follow_ms=80):
                self.last_ghost_use = time.monotonic()
                time.sleep(min(hold, 0.12))
                return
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
                    else:
                        _slot_behind(h, z_after, nx, gy, w, hp, 0x0010)
                    time.sleep(min(hold, 0.12))
                    if z_after == 1:
                        _u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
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
                        _u32.SetWindowPos(h, 1, gx, gy, w, hp, 0x0010)
                    else:
                        _slot_behind(h, z_after, gx, gy, w, hp, 0x0010)
                    time.sleep(hold)
                    _slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010)      # right back behind covering window
                    return
            if occ is not None and occ.active:
                # Single-monitor fully covered with OcclusionKeeper active: nudge frame in-place without minimizing
                _u32.SetWindowPos(h, 0, 0, 0, 0, 0, 0x0037)  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
                if hasattr(occ, "cycle"):
                    occ.cycle(gap_ms=45, follow_ms=100)
                time.sleep(0.10)
                return
            # Fallback when every monitor edge is 100% fullscreen-covered: focus-preserving min/restore behind `after`
            wp0 = _WP(ctypes.sizeof(_WP))
            _u32.GetWindowPlacement(h, ctypes.byref(wp0))
            zoomed0 = bool(_u32.IsZoomed(h))
            self._mark_internal_min(h)
            _u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE
            wp_clean = _WP(ctypes.sizeof(_WP), 0, 7, wp0.ptMin, wp0.ptMax, wp0.rcNorm)
            _u32.SetWindowPlacement(h, ctypes.byref(wp_clean))
            _slot_behind(h, after, 0, 0, 0, 0, 0x0013)  # place behind `after` before restoring
            _u32.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE (preserves wp0.rcNorm)
            if zoomed0:
                style = _u32.GetWindowLongW(h, -16)
                _u32.SetWindowLongW(h, -16, style | 0x01000000)
                if w > 0 and hp > 0:
                    _slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010 | 0x0020)
                else:
                    _slot_behind(h, after, 0, 0, 0, 0, 0x0013 | 0x0020)
            elif w > 0 and hp > 0:
                _slot_behind(h, after, r0.left, r0.top, w, hp, 0x0010)
            else:
                _slot_behind(h, after, 0, 0, 0, 0, 0x0013)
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
        woken = self.__dict__.setdefault("woken", {})
        refilled = self.__dict__.setdefault("_refilled", set())
        key = (h, _title(h))
        if not _needs_wake(tree):
            if key in woken:
                refilled.add(key)  # it can go blank again with the same title: then it is woken again
            return False
        last_w = self.__dict__.setdefault("_wake_ts", {})
        now = time.monotonic()
        if now - last_w.get(h, 0.0) < 1.5:
            return False
        if key in woken and (key not in refilled or now - woken[key] < 15):  # 15 s: content that comes and goes
            return False
        refilled.discard(key)
        woken[key] = last_w[h] = now
        self.__dict__.get("_occ_dirty", set()).discard(h)
        self._pulse_wake(h, hold=0.30)  # initial wake of blank canvas pane needs ~300ms for heavy SPAs (WhatsApp/Power Apps)
        return True

    def observe(self, target=None, mode="tree"):
        """-> dict(text, canvas, hwnd, rect, exe)."""
        lost = target is None and self._target_lost()
        w = self.resolve(target)
        if not lost:  # with the target closed the window in front is shown, but only observe(target=...) works in it
            self.win = w
        h = w.NativeWindowHandle
        trees, flat = self._snap(w)
        lines = self.reg.lines([n for n in flat if not n.get("offlist")])
        exe = _exe(_pid(h))
        r = trees[0]["rect"]
        g_tag = (" (background)" if (h in self.__dict__.get("_occluded_ghosts", ()) or h in self.__dict__.get("_awake_bg", ()))
                 else " (minimized/background)" if h in self.ghosts else "")
        head = f'window "{_clip(w.Name or "")}" hwnd={h} exe={exe} [{r[0]},{r[1]},{r[2]},{r[3]}]{g_tag}'
        canvas = self.canvas[h] = canvas_like(flat if len(trees) == 1 else flatten(trees[0]), r)
        whole = None
        if mode == "diff" and h in self.last:
            body = diff(self.last[h], lines)
        else:
            trim = exe.lower() in BROWSERS
            body = "\n".join(render(trim_browser_chrome(t) if trim else t, self.reg) if i == 0
                             else "popup:\n" + render(t, self.reg, 1) for i, t in enumerate(trees))
            whole = body
            body = cap_lines(body, SHOW_LINES, "find(), or observe(quiet=True) inside run(), for all")
            focused = next((self.reg.id_of(n) for n in flat if n["focused"]), None)
            if focused:
                body += f"\nfocused: {focused}"
                whole += f"\nfocused: {focused}"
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
        text = head + "\n" + body
        return {"text": text, "full": text if whole is None else head + "\n" + whole, "canvas": canvas, "hwnd": h,
                "rect": r, "exe": exe}

    def _not_ours(self, nh, cur_h):
        """A window that appeared while we work on cur_h but must not become the target by itself: claimed by
        another session, owned by another window, or one more top-level window of the same browser (the user and
        every session share one browser process, so nothing tells who opened it)."""
        if not inputs.virtual or inputs.consent or self.__dict__.get("_run_consent"):
            return False
        if self._claimed(nh):
            return True
        own = getattr(_u32, "GetWindow", lambda *a: 0)(nh, 4) or 0
        root = _root_owner(nh) or 0
        if own or (root and root != nh):
            return cur_h not in (own, root)
        return _class_name(cur_h).startswith("Chrome_WidgetWin_") and _pid(nh) == _pid(cur_h)

    def _claimed(self, h):
        locks = self.__dict__.get("locks")
        return bool(locks is not None and locks.other_active(h))

    def _skipped_windows(self):
        """Note about new windows that were not made the target, so the agent can pick one on purpose."""
        try:
            cur = self.win.NativeWindowHandle if self.win is not None else 0
            seen = self.__dict__.get("_seen_at_mark") or ()
            new = [h for h in _top_hwnds() if h != cur and h not in seen and h not in self.hidden and _title(h)
                   and cur and _pid(h) == _pid(cur) and self._not_ours(h, cur) and not self._claimed(h)
                   and not (getattr(_u32, "GetWindow", lambda *a: 0)(h, 4) or 0)]
        except Exception:
            return ""
        return "".join(f'\nnew window, not the target: hwnd={h} "{_clip(_title(h))}" (observe({h}) only if your '
                       "action opened it)" for h in new[:3])

    def after_action(self):
        """Validate step: full tree of a new unrelated window, else diff of the target (+popups)."""
        note = self._skipped_windows() if self.acted else ""
        return self._after_action() + note

    def _after_action(self):
        self.check_ghosts()
        try:
            if not self.acted:
                if getattr(self, "done_flag", False):
                    self.close_openers()
                    self.release_ghosts()
                    self.done_flag = False
                if self._alive(self.win):
                    h = self.win.NativeWindowHandle
                    g_tag = (" (background)" if (h in self.__dict__.get("_occluded_ghosts", ()) or h in self.__dict__.get("_awake_bg", ()))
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
            if new_hwnds and alive and inputs.virtual and not (inputs.consent or self.__dict__.get("_run_consent")):
                # In background mode the user is actively using other apps (or another window of the same Chrome PID):
                # ignore unrelated processes, popups owned by OTHER windows of the same PID (e.g. "Editar marcador"),
                # and non-modal browser flyouts (downloads/translate) so they NEVER hijack self.win.
                cur_h = self.win.NativeWindowHandle
                cur_pid = _pid(cur_h)
                fg_cur = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                fg_same_pid = bool(fg_cur and fg_cur != cur_h and cur_pid and _pid(fg_cur) == cur_pid)
                related = []
                for nh in new_hwnds:
                    anc = _root_owner(nh) or 0
                    own = getattr(_u32, "GetWindow", lambda *a: 0)(nh, 4) or 0
                    owner = own or (anc if anc != nh else 0)
                    if owner == cur_h:
                        if _modal(nh) or _class_name(nh) == "#32770":
                            related.append(nh)
                        elif isinstance(self.__dict__.get("before"), set):
                            self.before.add(nh)
                    elif owner and owner != cur_h:
                        if isinstance(self.__dict__.get("before"), set):
                            self.before.add(nh)
                    elif cur_pid and _pid(nh) == cur_pid and not fg_same_pid and not self._not_ours(nh, cur_h):
                        related.append(nh)
                    elif isinstance(self.__dict__.get("before"), set):
                        self.before.add(nh)
                new_hwnds = related
            new_hwnds = [h for h in new_hwnds if not self._claimed(h)]  # another session is working there
            lost = self._target_lost()
            if lost:  # as in find(): one more browser window may be the user's. Later runs did not lose the target
                told = self.__dict__.get("_lost_told") == self._win_hwnd
                new_hwnds = [h for h in new_hwnds if not told and _exe(_pid(h)).lower() not in BROWSERS]
            new = [w for h in new_hwnds if (w := self._window(h))]
            if new and alive:
                owned = [w for w in new if _root_owner(w.NativeWindowHandle) == self.win.NativeWindowHandle
                         and not _modal(w.NativeWindowHandle)]  # menus get diffed; a dialog becomes the target
                if len(owned) < len(new):
                    fg = _u32.GetForegroundWindow()
                    self.win = next((w for w in new if w.NativeWindowHandle == fg), new[-1])
                    return cap_lines(self.observe()["text"])
            elif new:
                self.win = new[-1]
                return cap_lines(self.observe()["text"])
            if not alive:
                owner = self._live_owner()
                if owner:
                    ow = self._window(owner)
                    if ow is not None:
                        self.win = ow
                        return "target window closed\n" + cap_lines(self.observe()["text"])
                if lost:
                    self._lost_told = self._win_hwnd
                    fg = _u32.GetForegroundWindow()  # named only: its content is none of our business, and long
                    return ("target window closed: observe(target=...) before the next action; windows() lists the open "
                            f'ones. In front, maybe the user\'s: "{_clip(_title(fg))}" hwnd={fg}')
                self.win = None
                return "target window closed\n" + cap_lines(self.observe()["text"])
            if fast:  # a canvas has no useful tree: skip the ~300 ms UIA diff
                return f'window "{_clip(self.win.Name or "")}" (canvas: tree diff skipped, use show() / ocr())'
            if already:  # observe() already ran after the last UI action in this run: skip duplicate UIA walk
                return f"{fresh[1]} (already observed in run)"
            known, t0 = self.win.NativeWindowHandle in self.__dict__.get("last", ()), time.monotonic()
            text = self.observe(mode="diff")["text"]
            if known and "\n(no change)" in text and time.monotonic() - t0 < 0.5:
                time.sleep(0.25)  # the effect may still be on its way: cheaper than another turn of the agent
                if not self._alive(self.win):
                    return self._after_action()  # the effect was to close it: told as such
                again = self.observe(mode="diff")["text"]
                notes = [x for x in text.splitlines() if x.startswith("note: ")]  # told once: not in the second text
                text = "\n".join([again, *notes])
            return text
        finally:
            self._run_consent = False
            if getattr(self, "done_flag", False):
                self.close_openers()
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
        was_ghost = self._is_ghost(h)
        self.ensure_ghost(h)
        just_ghosted = (not was_ghost) and self._is_ghost(h)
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

    def _checked(self, i, need_rect=False, allow_container_rename=False):
        rec = self._rec(i)
        live = self._live(rec)
        check_name = not (allow_container_rename and rec.get("role") in (CONTAINERS | {"document"}))
        why = stale_reason(rec, live, need_rect, check_name=check_name)
        if why:
            raise StaleTarget(f"id {i} {why}; observe again")
        return rec, live

    def _match(self, flat, role, name, loose=False):
        r = role.lower().replace(" ", "") if role else None
        t = name.lower() if name else None
        hits = [n for n in flat if (not r or n["role"].replace(" ", "") == r) and
                (not t or t in " ".join([n["name"], n["value"], *n.get("extra", [])]).lower())]
        if t:
            # exact name, then name match, then value; the page before the browser's own buttons
            hits.sort(key=lambda n: (n["name"].lower() != t, t not in n["name"].lower(), bool(n.get("frame"))))
            if loose and not hits:
                hits = loose_hits([n for n in flat if not r or n["role"].replace(" ", "") == r], name)
                hits.sort(key=lambda n: (_fold(n["name"]) != _fold(name), bool(n.get("frame"))))
        return hits

    def find(self, role=None, name=None, raw=False, fresh=False):
        """Search the target window (+popups, + windows opened by this action). Uses the latest
        snapshot first (hits are re-validated live before any action), then a fresh one."""
        lost = self._target_lost()  # then only the windows this action opened count, not the one in front
        cur, hits, loose = 0, [], []  # loose: for when no window has the exact name
        if not lost:
            w = self.resolve()
            h = cur = w.NativeWindowHandle
            if not fresh and h in self.flat:
                hits = [n for n in self._match(self.flat[h], role, name) if self.reg.id_of(n) in self.reg.current[h]]
            if not hits:
                _, flat = self._snap(w)
                hits = self._match(flat, role, name)
                loose = [] if hits else self._match(flat, role, name, loose=True)
        if not hits:
            for h, x in self._wins().items():
                if h in self.before or h == cur:
                    continue
                # nothing tells who opened one more browser window: with the target closed it may be the user's
                if not (self._claimed(h) or _exe(_pid(h)).lower() in BROWSERS if lost else self._not_ours(h, cur)):
                    _, f2 = self._snap(x)
                    hits = self._match(f2, role, name)
                    if hits:
                        self.win = x
                        break
        hits = hits or loose
        if lost and not hits:
            raise inputs.TargetClosed()
        ids = [self.reg.id_of(n) for n in hits]
        if raw:
            return ids
        lines = [node_line(i, n) for i, n in zip(ids, hits)]
        if len(lines) > FIND_LINES:
            lines[FIND_LINES:] = [f"... +{len(lines) - FIND_LINES} more (add name=, or raw=True for every id)"]
        return "\n".join(lines) or "(none)" + self._other_role(role, name)

    def _other_role(self, role, name):
        """Why a search found nothing: the same name under another role (an empty search box can be a group)."""
        if not role or not name:
            return ""
        flat = self.__dict__.get("flat", {}).get(getattr(self.resolve(), "NativeWindowHandle", 0), ())
        near = [f"""{self.reg.id_of(n)} {n['role']} "{_clip(n['name'])}\"""" for n in self._match(flat, None, name)[:3]]
        return f" with role={role}; same name: {', '.join(near)}" if near else ""

    def _instead(self, role, name):
        """For the error of a name that is not there: the same name in another role, else the most similar names."""
        try:
            other = self._other_role(role, name)
            if other or not name:
                return other
            flat = self.__dict__.get("flat", {}).get(getattr(self.resolve(), "NativeWindowHandle", 0), ())
            near = [f"""{self.reg.id_of(n)} {n['role']} "{_clip(n['name'], 120)}\"""" for n in similar_nodes(flat, name)]
            return f"; similar: {', '.join(near)}" if near else ""
        except Exception:
            return ""  # only a hint: the error it goes with matters more

    def _only_loose(self, ids, name):
        reg = self.__dict__.get("reg")
        return bool(ids and name and reg is not None and ids[0] in reg.rec and is_loose(reg.rec[ids[0]], name))

    def _inexact(self, ids, name):
        """The hit only contains the name ("Duplicate all" for "Duplicate") or differs in accents."""
        reg = self.__dict__.get("reg")
        return bool(ids and name and reg is not None and ids[0] in reg.rec and not is_exact(reg.rec[ids[0]], name))

    def _being_opened(self, role, name, ids=()):
        """ids of an element that the previous action is still opening: polled for up to OPEN_WAIT, so agents need no
        sleep() between steps. ids: an inexact match, used only when the exact name does not come. With no recent action
        the screen is not about to change: those ids at once."""
        d = self.__dict__
        t = d.get("_acted_before")
        t0 = time.perf_counter()
        refresh = t0 + 1.5
        if t is not None and t0 - t < ACTED_LATELY:
            while (not ids or self._inexact(ids, name)) and time.perf_counter() - t0 < (EXACT_WAIT if ids else OPEN_WAIT):
                self.stop()
                time.sleep(0.15)
                if time.perf_counter() >= refresh:
                    refresh = float("inf")
                    self._wake_again()  # a covered page can go on showing an old tree
                try:
                    ids = self.find(role=role, name=name, raw=True, fresh=True)
                except inputs.TargetClosed:
                    ids = ()
                except Exception as err:
                    if type(err).__name__ != "COMError":
                        raise
        if not ids and not d.get("_reading"):
            d["_acted_at"] = None  # nothing was done, and the wait is over: the next missing name fails at once
        return ids

    def _id(self, i, name, role, anything=False):
        if i is not None:
            return i
        if not name and not role and not anything:
            raise ValueError("say which element: an id, name= or role= (the id given was None)")
        closed = None
        try:
            ids = self.find(role=role, name=name, raw=True)
        except inputs.TargetClosed as err:
            ids, closed = [], err  # the last action closed its window: the next one may still be on the way
        reg = self.__dict__.get("reg")
        if ids and reg is not None and ids[0] in reg.rec:
            if stale_reason(reg.rec[ids[0]], self._live(reg.rec[ids[0]]), need_rect=True):
                ids = self.find(role=role, name=name, raw=True, fresh=True)
        if not ids or self._inexact(ids, name):
            ids = self._being_opened(role, name, ids)
        if closed is not None and not ids:
            raise closed
        if not ids:
            raise LookupError(f"no element name={name!r} role={role!r}" + self._instead(role, name))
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
        end = time.monotonic() + 0.25
        while not _in_front(h) and time.monotonic() < end:
            time.sleep(0.01)
        if not _in_front(h):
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

    def browser_tabs(self, target=None):
        """The tabs of a window of the user's browser, with ids for click(); None when the window is no browser."""
        if target is None and self._target_lost():
            raise inputs.TargetClosed()  # the window in front is the user's
        w = self.resolve(target)
        h = w.NativeWindowHandle
        if _exe(_pid(h)).lower() not in BROWSERS:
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

    def _wait_moved(self, place, old):
        """After a scroll: wait up to 0.65 s for place() to change from `old`, then until it has stayed the same for
        0.2 s (a page glides, and a busy browser publishes positions late), 1 s in all once it moves."""
        t0 = since = time.monotonic()
        last = old
        while True:
            time.sleep(0.03)
            t = time.monotonic()
            try:
                now = place()
            except Exception:  # a list can make the row again while it scrolls
                if t - t0 >= 0.65:
                    return
                continue
            if old is None:  # it could not be read before the scroll: this is where it starts
                old = last = now
            if now != last:
                last, since = now, t
            elif t - since >= 0.2 and now != old:
                return
            if t - t0 >= (0.65 if now == old else 1):
                return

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
                sip = _get_pattern(self._ctl(tgt), "GetScrollItemPattern")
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
                    sp = _get_pattern(self._ctl(sc), "GetScrollPattern")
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
                or bool(_u32.IsIconic(h))
                or _is_occluded(h, ghost=False))

    @staticmethod
    def _beside_user(h):
        """True when the user has another window of h's browser in front: all of them share one keyboard focus."""
        try:
            fg = _u32.GetForegroundWindow()
            fg = (_root_owner(fg) or fg) if fg else 0  # a bubble or dialog counts as its window
            return bool(fg and fg != h and _user_window(fg) and inputs._beside_front(h, fg)
                        and _exe(_pid(h)).lower() in BROWSERS)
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
                and name not in _CAPTION):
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
                raise StaleTarget(f"id {i} {why}; observe again")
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
            raise GuardBlocked(f"id {i} {rec['name']!r} is the browser's own button: it closes the tab or the whole window, "
                               "not something in the page. key('ctrl+w') closes the tab; run(..., confirm=True) if you "
                               "really mean this button")
        self._reset_wake(rec["hwnd"])
        x0, y0, x1, y1 = live["rect"]
        cx, cy = self._row_center(rec, live)
        ch_hwnd = inputs._child_target(rec["hwnd"], cx, cy)
        is_chrome = _class_name(ch_hwnd).startswith("Chrome_WidgetWin_")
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
                        p = _get_pattern(ctl, "GetInvokePattern")
                        if p:
                            inputs.notify_click(cx, cy, button)
                            press = lambda: p.Invoke(waitTime=0)
                            if inputs.virtual and rec["role"] in ("button", "split button") and _is_file_dialog(rec["hwnd"]):
                                _press_dialog_button(rec["hwnd"], ctl.NativeWindowHandle, press, rec["name"], self.stop)
                            else:
                                press()
                            return
                    except DialogIgnored:
                        raise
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
                pop, area = _list_window(rec["hwnd"], box["rect"])
                if pop and not (area[0] <= cx < area[2] and area[1] <= cy < area[3]):
                    raise StaleTarget(f"id {i} {_clip(rec['name'])!r} is further up or down in the open list: "
                                      "set_value(id of the list, option) finds it and picks it")
                option = bool(pop)
                if not pop and self._list_elsewhere(rec, box):
                    return
            self._spare_user(i, rec, live, lambda: inputs.vclick_at(
                cx, cy, button, 2 if double else 1, hwnd=pop if pop and _u32.IsWindow(pop) else rec["hwnd"],
                **({"activate": False} if option else {})), button)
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
        if _frame_rect(rec["hwnd"], w):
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
                    raise FocusFailed(f"{rec.get('role')} {_clip(rec.get('name') or '')!r} already has the keyboard, but "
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
        if _class_name(h) == "Chrome_WidgetWin_1" and _is_occluded(h, ghost=h in self.__dict__.get("ghosts", ())):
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
            raise FocusFailed(f"could not put the cursor in {rec.get('role')} {_clip(rec.get('name') or '')!r}: nothing "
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

    def _holds_all(self, h, text):
        """Compare the whole text of the focused editor (the accessible value stops at 500 characters: old text left
        below went unseen). True / False / None when it does not let us copy. Leaves the cursor at the end."""
        want, seen = _squash(text), None
        for wait in (0.10, 0.4, 0.9):  # a busy editor selects late: copying too early only gives one line
            got = self.copy(hwnd=h, _wait=wait)
            if got:
                seen = _squash(got) == want
                if seen:
                    break
        inputs.vkey("ctrl+end", hwnd=h)  # never leave everything selected: the next key would replace it
        return seen

    def _steady_front(self, quiet=0.4, timeout=2.5):
        """Wait until the same window has been in front for `quiet` seconds."""
        fg, since, end = _u32.GetForegroundWindow(), time.monotonic(), time.monotonic() + timeout
        while time.monotonic() < end:
            self.stop()
            time.sleep(0.03)
            now = _u32.GetForegroundWindow()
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

    def copy(self, id=None, name=None, role=None, hwnd=None, _wait=0.05):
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
                    tp = _get_pattern(ctl, "GetTextPattern")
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
                if eh and _class_name(eh) in ("Edit", "RichEdit20W", "RichEdit20A", "RICHEDIT50W", "RichEditD2DPT"):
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
            if _u32.GetWindowRect(h, ctypes.byref(rw)) and rw.right > rw.left and rw.bottom > rw.top:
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
        with _clip_lock(stop=self.stop):
            prev = _clip_save()
            sentinel = f"__WINHANDS_COPY_{time.monotonic_ns()}__"
            ours = {sentinel}  # any other text found at the end was copied by the user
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
                if used:
                    new = _clip_keep(prev, ours, h)
                    if new is not prev and _clip_same_app(h):
                        unsure = (_clip_get(), new)
                    else:
                        prev = new
                used = True
                _clip_set_transient(sentinel)
                if inputs.virtual:
                    inputs.vkey("ctrl+a", hwnd=h)
                    time.sleep(wait)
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
                        if inputs.virtual and _clip_by_user(h):  # their Ctrl+C, not the answer of the page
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
                try:
                    seen = [t for t in ours if t != sentinel]
                    known = seen or ([shown] if shown and inputs.user_idle() < 3 else [])
                    if unsure and (unsure[0] is None or known and not any(
                            unsure[0] in t or shows_part_of(t, unsure[0]) for t in known)):
                        prev = unsure[1]  # an image or files, or not a text of the page: the user copied it
                    _clip_give_back(prev, ours, h)
                except Exception:
                    pass

    def paste(self, text, id=None, name=None, role=None, replace=False, hwnd=None, _retry_rec=None):
        """Paste exact text (ideal for multi-line formulas / Monaco editors) via Ctrl+V in background without
        stealing focus, saving and restoring all clipboard formats."""
        self.stop()
        self.acted = True
        h, rec, live = hwnd, None, None
        if id is not None or name is not None or role is not None:
            rec, live = self._checked(self._id(id, name, role))
            h = rec["hwnd"]
            x0, y0, x1, y1 = live["rect"]
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            if inputs.virtual:
                if _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_"):
                    self._require_focus(rec, live, h)
                    if replace:
                        self._write_checked(rec, h, text, lambda: self.paste(text, hwnd=h, replace=True,
                                                                             _retry_rec=(rec, live)))
                        return
                else:
                    inputs.vclick_at(cx, cy, hwnd=h)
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
        is_chr = _class_name(h).startswith("Chrome_WidgetWin_") if inputs.virtual else False
        with _clip_lock(stop=self.stop):
            prev = _clip_save()
            tpid = _pid(h) if h else 0

            def _make_offer():
                try:
                    return _clip_offer(text, target_pid=tpid)
                except TypeError:
                    return _clip_offer(text)

            try:
                read = _make_offer()
                if read is None:
                    _clip_set_transient(text)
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
                got_read = False
                if read is not None:
                    # keep the text on the clipboard until the app really read it (a background page can take
                    # seconds); restoring earlier makes it paste the user's old clipboard. If the first Ctrl+V
                    # goes unread (cold Monaco focus or dropped WA_ACTIVE), re-arm WA_ACTIVE, re-focus, and retry once.
                    # Without replace there is no second one: a first Ctrl+V that was only late would paste twice.
                    can_retry = replace and inputs.virtual and (rec is not None or is_chr)
                    first_budget = min(1.2, PASTE_READ_TIMEOUT) if can_retry else (
                        PASTE_READ_TIMEOUT if replace or not is_chr else max(PASTE_READ_TIMEOUT, 8.0))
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
                            if is_chr or _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_"):
                                self._require_focus(rec, live, h)
                            else:
                                inputs.vclick_at(cx, cy, hwnd=h)
                                time.sleep(0.04)
                        prev = _clip_keep(prev, {str(text)}, h)
                        read2 = read = _make_offer()
                        if read2 is None:  # nobody tells when it is read: like a first paste without an offer
                            _clip_set_transient(text)
                        if replace:  # after the offer, as above
                            self._clear_field(rec, h, is_chr)
                        inputs.vkey("ctrl+v", hwnd=h)
                        sent = time.monotonic()
                        if read2 is not None:
                            end2 = sent + PASTE_READ_TIMEOUT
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
            finally:
                try:
                    _clip_give_back(prev, {str(text)}, h)
                except Exception:
                    pass

    @staticmethod
    def _is_address_bar(rec):
        # "frame": it belongs to the browser, not to the page ("Email address")
        return rec.get("role") == "edit" and rec.get("frame", True) and any(
            k in (rec.get("name") or "").lower() for k in ("direcciones", "address", "search bar", "url"))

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
        if rec.get("role") != "combo box" or not _class_name(rec["hwnd"]).startswith("Chrome_WidgetWin_"):
            return i
        reg, flat = self.__dict__.get("reg"), self.__dict__.get("flat", {}).get(rec["hwnd"], ())
        box = next((n for n in flat if n["role"] == "combo box" and reg.id_of(n) == i), None)
        edit = next((n for n in all_nodes(box) if n["role"] == "edit"), None) if box else None
        return reg.id_of(edit) if edit else i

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
        if not any(_u32.IsWindowVisible(p) and _popup_owner(p) and _u32.GetWindowLongW(p, -20) & 0x08000000
                   and not _title(p) and _u32.GetWindowRect(p, ctypes.byref(r))
                   and r.right - r.left >= wide for p in _owned(rec["hwnd"])):
            return False
        box = {**box, "hwnd": rec["hwnd"]}  # a node of the tree does not say its window
        own = self._own_options(self._ctl(box))
        hits = [c for c in own if c.Name == rec.get("el_name", rec["name"]) and c.IsEnabled]
        if len(hits) != 1:
            raise StaleTarget(f"{_clip(rec['name'])!r} could not be told in the open list, and nothing was picked: "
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
                    raise GuardBlocked(f"picking {hit.Name!r} is risky: ask the user, then run(..., confirm=True)")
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
        is_chrome = _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")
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
        cls = _class_name(eh) if eh else ""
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
        fg0 = _u32.GetForegroundWindow()
        ctl.GetValuePattern().SetValue(text, waitTime=0)
        if inputs.virtual and not inputs.consent and _user_window(fg0) and _u32.GetForegroundWindow() != fg0:
            _give_foreground(fg0)

    def action(self, id=None, what="invoke", name=None, role=None):
        """Semantic action: invoke | toggle | select | expand | collapse | scroll_into_view | focus."""
        self.acted = True
        i = self._id(id, name, role)
        rec, live = self._checked(i)
        h = rec["hwnd"]
        if what in ("invoke", "toggle", "select") or (  # (in a browser the other two can be a plain click)
                what in ("expand", "collapse") and _class_name(h).startswith("Chrome_WidgetWin_")):
            self._risky_guard(rec)
        self._reset_wake(h)
        c = self._ctl(rec)
        x0, y0, x1, y1 = live["rect"]
        has_rect = x1 > x0 and y1 > y0
        if has_rect:
            cx, cy = self._row_center(rec, live)
            inputs.notify_click(cx, cy)
        if what == "focus":
            if (inputs.virtual and has_rect and rec["role"] in ("edit", "combo box") and not _in_front(h)
                    and _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")):
                self._require_focus(rec, live, h)  # background focus: no window comes to the front
                return None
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
                    p = _get_pattern(c, "GetSelectionItemPattern")
                    if p:
                        fg0 = getattr(_u32, "GetForegroundWindow", lambda: 0)()
                        try:
                            p.Select(waitTime=0)
                            if not inputs.consent and fg0 and fg0 != h and _user_window(fg0) and getattr(_u32, "GetForegroundWindow", lambda: 0)() != fg0:
                                _give_foreground(fg0)
                            return None
                        except Exception:
                            pass
                self._spare_user(i, rec, live, lambda: inputs.vclick_at(cx, cy, hwnd=h))
                return None
        if what == "scroll_into_view":
            lbl = self._row_label(rec)
            if lbl and lbl.get("el") is not None:
                try:
                    p_lbl = _get_pattern(self._ctl(lbl), "GetScrollItemPattern")
                    if p_lbl:
                        return p_lbl.ScrollIntoView()
                except Exception:
                    pass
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
        return "\n" in text or "\r" in text or len(text) > 20 or any(ord(c) > 0xFFFF for c in text)

    def type(self, text, id=None, name=None, role=None, enter=False, real=False):
        """With a target: SetValue if settable (instant, background) else background virtual click + WM_CHAR/paste.
        Without: background virtual keystrokes into the target window (real=True forces foreground + SendInput).
        enter=True in a chat app (CHAT_APPS) needs confirm=True: Enter sends the message."""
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
                except inputs.InputNotDelivered:
                    raise  # the app may still take that text: typing it as well would write it twice
                except Exception:
                    pass  # this field cannot be set: type into it below
                else:
                    if enter:
                        if inputs.virtual and not real:
                            time.sleep(0.03)
                            inputs.vkey("enter", hwnd=h)
                        else:
                            self._front(w)
                            inputs.press("enter")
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
                        inputs.vkey("enter", hwnd=h)
                        if ctl_ab is not None:
                            time.sleep(0.12)
                            try:
                                if (want and ctl_ab.HasKeyboardFocus
                                        and _bare_url(ctl_ab.GetValuePattern().Value or "") == _bare_url(want)):
                                    inputs.vkey("enter", hwnd=h)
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
                    self._break_guard(text, w)
                    inputs.vclick_at(cx, cy, hwnd=h)
                    time.sleep(0.04)
                    inputs.vtext(text, hwnd=h)
                taken = before is not None and self._check_typed(rec, text, before, enter, seen)
                if enter and taken:  # Enter would go to what the page shows next
                    return "The page took the text by itself and emptied the field: Enter was not pressed"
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
            if _class_name(h).startswith("Chrome_WidgetWin_") and self._needs_paste(text):
                self.paste(text, hwnd=h)
            else:
                self._break_guard(text, w)
                inputs.vtext(text, hwnd=h)
            if enter:
                inputs.vkey("enter", hwnd=h)
            return
        self._break_guard(text, w, real=True)
        self._front(w)
        inputs.text(text)
        if enter:
            inputs.press("enter")

    def key(self, spec, times=1, real=False):
        """Shortcut or key into the target window: key('ctrl+s'), key('enter', times=3). Works in background
        by default (real=True forces foreground + scan codes).
        Enter / ctrl+enter in a chat app (CHAT_APPS) needs confirm=True: it sends the message."""
        self.acted = True
        if not real:
            self._target_there()
        if presses_enter(spec):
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
                    and h != getattr(_u32, "GetForegroundWindow", lambda: 0)()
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
            is_chrome = _class_name(inputs._child_target(h, cx, cy)).startswith("Chrome_WidgetWin_")
            if is_chrome and h != _u32.GetForegroundWindow():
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
                                sp.Scroll(2, amt)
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
                            sip = _get_pattern(self._ctl(tgt), "GetScrollItemPattern")
                            if sip:
                                sip.ScrollIntoView()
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

    @staticmethod
    def _find_dialog_edit(dh):
        """Find the file-name Win32 Edit HWND inside a #32770 Common Item Dialog (locale-independent via ID 1148)."""
        item = inputs._u32.GetDlgItem(dh, 1148)  # cmb13 (ComboBoxEx32) or edt1 (Edit)
        if not item:
            return 0
        if _class_name(item) in inputs.EDIT_CLASSES:
            return item
        found = []

        @_ENUM_PROC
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
            if getattr(self, "parker", None) and (parent_h in self.ghosts or parent_h in self.__dict__.get("_awake_bg", ())):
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
                            _root_owner(cand) == parent_h or _pid(cand) == pid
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
            if _class_name(h) == "#32770":
                dh = h
                parent_h = _root_owner(dh) or self.__dict__.get("_dialog_owners", {}).get(dh, 0)
            else:
                parent_h = h
                end = time.monotonic() + min(timeout, 2.0)
                while time.monotonic() < end:
                    dh = _dialog_of(parent_h) or 0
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
            title0 = _title(dh)
            _submit_text(folder)
            end_nav = time.monotonic() + 0.50
            while time.monotonic() < end_nav and _u32.IsWindow(dh):
                time.sleep(0.03)
                eh_now = self._find_dialog_edit(dh) or eh
                if _title(dh) != title0:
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
        while time.monotonic() < end_close and _u32.IsWindow(dh):
            time.sleep(0.03)
        if _u32.IsWindow(dh):
            raise TimeoutError("file picker dialog did not accept the file(s); check path or file filter")
        if parent_h and _u32.IsWindow(parent_h):
            pw = self.auto.ControlFromHandle(parent_h)
            if pw is not None:
                self.win = pw
            self._reset_wake(parent_h)
        names = ", ".join(os.path.basename(p) for p in abs_paths)
        return f"uploaded {len(abs_paths)} file(s): {names}"

    def _wake_again(self):
        if inputs.virtual and self.win is not None and self._alive(self.win):
            self._reset_wake(self.win.NativeWindowHandle)

    def _skips_address_bar(self, name, role):
        """role="edit" alone in a browser means a field of the page."""
        if name is not None or role is None or role.lower() != "edit":
            return False
        try:
            wh = self.win.NativeWindowHandle if self._alive(self.win) else 0
            return bool(wh and _exe(_pid(wh)).lower() in BROWSERS)
        except Exception:
            return False

    def _page_blank(self):
        h = self.__dict__.get("_win_hwnd", 0)
        flat = self.__dict__.get("flat", {}).get(h)
        return bool(flat) and _class_name(h) == "Chrome_WidgetWin_1" and _needs_wake(flat[0])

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
                if not (blank and time.time() - blank < BLANK_WAIT):
                    missing = 0 if ids else missing + 1
            except inputs.TargetClosed:
                return True  # it went away with its window
            except Exception as err:
                if type(err).__name__ != "COMError":
                    raise
                missing = blank = 0
            late = time.time() >= end
            if missing > 1 and (seen or late or acted is None or time.perf_counter() - acted >= SHOW_UP):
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
        closed, loose, exact_until = None, None, time.time() + EXACT_WAIT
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
        if not _in_front(w.NativeWindowHandle):
            _may_take_front()  # before un-minimizing: refused means the window stays where it was
        self.unghost(w.NativeWindowHandle, minimize=False)
        self._front(w)
        self.win = w
        return w.Name

    def app(self, cmd, title=None, timeout=15.0, background=False):
        """Launch a program / path / URI (e.g. shell:AppsFolder\\<AUMID>) and target its window."""
        ok, exists = bool(self.__dict__.get("confirmed")), os.path.exists(cmd)
        if not exists:  # %LOCALAPPDATA%\x.exe, as cmd.exe reads it (os.path.expandvars also takes PowerShell's $path)
            cmd = re.sub(r"%([^%]+)%", lambda m: os.environ.get(m[1], m[0]), cmd)
            exists = os.path.exists(cmd)
        if not ok and not exists and runs_commands(cmd):
            raise GuardBlocked(f"app({cmd!r}) would run commands: ask the user, then run(..., confirm=True)")
        if re.match(r"\s*https?:", cmd, re.I):
            raise ValueError("app() does not open web pages: open_url('https://...') opens one in the background")
        self.acted = True
        before = set(_top_hwnds()) - self.hidden
        fg0 = _u32.GetForegroundWindow()
        keep = inputs.virtual and not inputs.consent and _user_window(fg0)  # the user's game/video/work stays in front
        if re.match(r"^[a-z][a-z0-9+.-]+:", cmd, re.I):  # (one letter is a drive)
            os.startfile(cmd)  # URI / shell: activation runs outside our process tree
        else:
            self._spawn(f'"{cmd}"' if exists else cmd, show=7 if background else 4 if keep else None,
                        **({"shell": True} if ok else {}))
        end = time.time() + timeout
        transient = None
        tl = title.lower() if title else None
        use_win32 = "_wins" not in self.__dict__ and getattr(self, "auto", None) is not None
        while time.time() < end:
            self.stop()
            new = []
            if use_win32:
                for h in _top_hwnds():
                    if h in before or h in self.hidden:
                        continue
                    nm = _title(h)
                    if not nm and not _modal(h):
                        continue
                    if _exe(_pid(h)).lower() in SHELL_HOSTS:
                        continue
                    if tl and tl not in nm.lower():
                        continue
                    w = self.auto.ControlFromHandle(h)
                    if w is not None:
                        new.append((h, w, nm))
                        break
            else:
                for h, w in self._wins().items():
                    if h in before or not self._usable(w):
                        continue
                    nm = self._win_name(w, h)
                    if not tl or tl in nm.lower():
                        new.append((h, w, nm))
            if new:
                h, w, nm = new[0]
                self._guard(w)
                was_alive = self._alive(w)
                note = ""
                if background:
                    self.minimize(h)
                if keep:
                    note = self._keep_front(fg0, h, before)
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
            time.sleep(0.08)
        if transient is not None:
            self.before = set(_top_hwnds()) - self.hidden
            if self._alive(self.win):
                prev = self._win_name(self.win, self.win.NativeWindowHandle)
                return f"{prev or transient} (handed off to existing window)"
            return f"{transient} (transient window closed)"
        raise TimeoutError(f"no new window after launching {cmd!r}")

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
        cmd = own or _browser_command(self.resolve().NativeWindowHandle)
        if not cmd:
            raise RuntimeError("open_url() opens the address in the browser and profile of the target window, and the "
                               "target is not a window of a known browser: observe(target='Brave') first")
        if not own and _private_window(self.auto.ControlFromHandle(self.resolve().NativeWindowHandle)) is not False:
            raise RuntimeError("open_url() opens the address in the normal profile, with its history and accounts, and the "
                               "target is a private window, or it could not be told. Nothing was opened: use the address "
                               "bar of that window")
        came_from = self.win.NativeWindowHandle if self._alive(self.win) else 0
        try:
            return self._open_in_opener(cmd, url, timeout, came_from)
        finally:
            # nothing was opened: the target is still the window from before, not the page of winhands
            if self.__dict__.pop("_nothing_open", False) and came_from and _u32.IsWindow(came_from):
                self.win = self.auto.ControlFromHandle(came_from)

    def _open_in_opener(self, cmd, url, timeout, came_from):
        self._nothing_open = True
        h, mark, js = self._opener(cmd)
        if came_from != h:
            self._before_opener = came_from
        shows = lambda: _title(h).startswith(mark)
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
        title = _title(h)
        if title.startswith(mark):
            self._nothing_open = True
            raise TimeoutError("no page was left open: the address was probably a download, and the browser closed its tab")
        if not loaded and _no_page_yet(title):  # a title that keeps changing has loaded
            raise TimeoutError(f"the page has not loaded after {timeout:g} s: its window shows {title!r}. It may be slow, or "
                               "a download. wait_for() what you need there")
        self._guard(self.win)  # the page itself can be on the denylist: said now, not at the next step
        return title

    def _until(self, ok, timeout):
        end = time.monotonic() + timeout
        while not ok():
            self.stop()
            if time.monotonic() >= end:
                return False
            time.sleep(0.03)
        return True

    def _until_titled(self, h, timeout, mark):
        """The page has loaded: its window has a title, and it has not changed for 0.6 s (redirections). False also when
        its tab was closed and the page of winhands (mark) is in view again."""
        end, last, since = time.monotonic() + timeout, None, 0.0
        while time.monotonic() < end:
            self.stop()
            if not _u32.IsWindow(h):
                raise inputs.TargetClosed("the window that was opening the address was closed: the page is gone")
            t, now = _title(h), time.monotonic()
            if t != last:
                last, since = t, now
            elif not _no_page_yet(t) and now - since >= 0.6:
                return not t.startswith(mark)
            time.sleep(0.03)
        return False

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
            if not _u32.IsWindow(h):
                raise inputs.TargetClosed("the window that opens addresses was closed: nothing was opened")
            got[:] = [n for n in self._opener_nodes(h) if n["role"] == "button" and n["name"] == "Open address"
                      and n["rect"][2] > n["rect"][0] and n["rect"][3] > n["rect"][1]]
            return bool(got) and shows()
        return got[0] if self._until(ready, timeout) else None

    def _opener(self, cmd):
        """(window, title mark, file) of the page that opens addresses for this browser and profile. Made once."""
        openers = self.__dict__.setdefault("_openers", {})
        got = openers.get(cmd)
        if got and _u32.IsWindow(got[0]):
            self.win = self.auto.ControlFromHandle(got[0])
            try:
                self.resolve()
            except PermissionError:  # it shows a page of the denylist: that window is not touched again
                got = None  # its entry stays until the new one: it says whose window that is
            if got and (_title(got[0]).startswith(got[1]) or self._opener_tab(got[0], got[1])):
                return got
        folder = _GHOST_DIR / "open"
        folder.mkdir(parents=True, exist_ok=True)
        for f in folder.glob("open-*"):  # left by sessions that are gone
            pid = f.name.split("-")[1]
            if pid.isdigit() and int(pid) != os.getpid() and not _alive_pid(int(pid)):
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
        page.write_text(OPENER % {"mark": mark, "name": name}, encoding="utf-8")

        def launch():
            inputs._look()
            lost.append((cmd, mark, folder / f"{name}.js"))
            self.app(f'{cmd} --new-window "{page.as_uri()}"', title=mark, timeout=30, background=True)
        fg = _u32.GetForegroundWindow()
        front = (_root_owner(fg) or fg) if fg else 0
        if front and _user_window(front) and "\\" + _exe(_pid(front)).lower() in cmd.lower():
            inputs.in_user_pause("open its window for addresses", launch)
        else:
            launch()
        h = self.win.NativeWindowHandle if self.win else 0
        if not _u32.IsWindow(h) or not _title(h).startswith(mark):  # app() leaves the target when the window is gone
            raise RuntimeError("the window that opens addresses was closed at once. Nothing was opened: try again")
        self.resolve()
        openers[cmd] = got = (h, mark, folder / f"{name}.js")
        lost.pop()
        return got

    def _opener_window(self, mark):
        return next((h for h in _top_hwnds() if _title(h).startswith(mark)), 0)

    def close_openers(self):
        """The task is over: close the windows that open addresses, unless they hold a page the agent opened."""
        for cmd, (h, mark, js) in list(self.__dict__.get("_openers", {}).items()):
            try:
                if _u32.IsWindow(h):
                    tabs = [n for n in self._opener_nodes(h) if n["role"] == "tab item" and self._is_strip_tab(h, n["rect"][1])]
                    if not _title(h).startswith(mark) or len(tabs) != 1:
                        continue
                    _u32.PostMessageW(h, 0x0010, 0, 0)  # WM_CLOSE
                    if self.__dict__.get("_win_hwnd") == h:  # we closed it: the target is the one from before
                        was = self.__dict__.get("_before_opener", 0)
                        self.win = self.auto.ControlFromHandle(was) if was and _u32.IsWindow(was) else None
                js.with_suffix(".html").unlink(missing_ok=True)
                self._openers.pop(cmd, None)
            except Exception:
                pass  # best effort: the page says what it is
        for item in list(self.__dict__.get("_lost_openers", ())):
            h = self._opener_window(item[1])
            if h:
                _u32.PostMessageW(h, 0x0010, 0, 0)
                item[2].with_suffix(".html").unlink(missing_ok=True)
                self._lost_openers.remove(item)

    def wait_window(self, title=None, exe=None, timeout=30.0):
        """Block until a top-level window matching title substring and/or exe name exists, then target it."""
        t, e, end = (title or "").lower(), (exe or "").lower(), time.time() + timeout
        use_win32 = "_wins" not in self.__dict__ and getattr(self, "auto", None) is not None
        hidden = self.__dict__.get("hidden") or ()
        while True:
            self.stop()
            if use_win32:
                for h in _top_hwnds():
                    if h in hidden:
                        continue
                    nm = _title(h)
                    if not nm or (t and t not in nm.lower()):
                        continue
                    ex = _exe(_pid(h)).lower()
                    if ex in SHELL_HOSTS or (e and ex != e):
                        continue
                    w = self.auto.ControlFromHandle(h)
                    if w is not None:
                        self._guard(w)
                        self.win = w
                        return self._win_name(w, h) or nm
            else:
                for w in self._wins().values():
                    try:
                        ok = self._usable(w) and t in (w.Name or "").lower() and (not e or _exe(w.ProcessId).lower() == e)
                    except Exception:
                        continue
                    if ok:
                        self._guard(w)
                        self.win = w
                        return w.Name
            if time.time() >= end:
                break
            time.sleep(0.08)
        raise TimeoutError(f"no window title~{title!r} exe={exe!r} after {timeout}s")

    reclaim = None  # reclaim(hwnd) -> bool: the server's FocusGuard way past Windows' foreground lock

    def _keep_front(self, fg0, h, before=()):
        """app() opened a window while the user has another one in front (a game, a video, their work): if the new
        window took the foreground, hand it back (retrying briefly while Chromium finishes activating); if it shows
        on top, put it right behind the user's window. A window the user switched to meanwhile is theirs: followed."""
        for _ in range(4):
            time.sleep(0.12)
            fg = _u32.GetForegroundWindow()
            if before and fg and fg != fg0 and fg in before and fg != h and _user_window(fg) and inputs.user_idle() < 1.5:
                fg0 = fg
            if _u32.IsWindow(fg0) and fg != fg0:
                if not _give_foreground(fg0) and self.reclaim:
                    self.reclaim(fg0)
            if _u32.IsWindow(h) and not _u32.IsIconic(h):
                _slot_behind(h, fg0, 0, 0, 0, 0, 0x0013)  # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE (never promotes to TOPMOST)
            if _u32.GetForegroundWindow() == fg0:
                return " (opened behind the user's window: work on it in the background)"
        return f" (it took the screen from the user's {_title(fg0)!r}: could not give it back)"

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
    def _spawn(cmd, show=None, shell=False):
        """Launch outside our process tree: MCP clients put the server in a kill-on-close job, so
        a plain child app would die (unsaved work included) when the session ends. Never inherit
        our stdio either: under MCP stdio it would corrupt/hold the protocol pipe.
        show: nCmdShow for the app's first window (4 SW_SHOWNOACTIVATE, 7 SW_SHOWMINNOACTIVE); apps may ignore it.
        shell=True lets cmd.exe read a line that is not a program ("start x", "a & b"): only with the user's yes."""
        cmd = Desk._resolve_app_cmd(cmd)
        exe, rest = split_program(cmd)
        found = exe if os.path.isfile(exe) else shutil.which(exe)
        if not shell and found and found.lower().endswith((".cmd", ".bat")) and re.search(r"[&|<>^%\r\n]", rest):
            # Windows runs these through cmd.exe, which reads the arguments too, whoever starts them
            raise GuardBlocked(f"app({cmd!r}) has shell syntax: ask the user, then run(..., confirm=True)")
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
        if found and rest and not shell and not found.lower().endswith((".exe", ".com", ".cmd", ".bat")):
            os.startfile(found, "open", rest, "", 1 if show is None else show)  # a script or document, with its program
            return
        if found and not shell:
            if not rest:  # one path and nothing else: cmd.exe opens a document, and asks for a program that needs an admin
                cmd, shell = f'"{found}"', True
            else:
                cmd = f'"{found}" {rest}'
        try:  # what WMI can't run: best effort breakaway
            subprocess.Popen(cmd, shell=shell, **io, creationflags=subprocess.DETACHED_PROCESS
                             | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError:
            try:
                subprocess.Popen(cmd, shell=shell, **io, creationflags=subprocess.DETACHED_PROCESS)
            except FileNotFoundError:
                raise FileNotFoundError(f"no program {exe!r}: give a path, a program on the PATH or an address like "
                                        "ms-settings:display") from None
            except OSError as e:
                if getattr(e, "winerror", 0) != 740 or not found:  # ERROR_ELEVATION_REQUIRED: Windows asks the user
                    raise
                os.startfile(found, "open", rest)

    def sh(self, cmd, timeout=30, confirm=None):
        """confirm is not a value of sh(): run(..., confirm=True) is what the user's yes allows."""
        if not self.confirmed:
            raise GuardBlocked("sh() runs shell commands: ask the user, then run(..., confirm=True)")
        utf8 = "try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false } catch {}\n"
        if _FIRST_STATEMENT.match(cmd):
            utf8 = ""  # PowerShell takes these only as the first statement of a script
        r = subprocess.run(["powershell", "-NoProfile", "-Command", utf8 + cmd], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
        return (_console_text(r.stdout) + _console_text(r.stderr)).strip()[:2000]

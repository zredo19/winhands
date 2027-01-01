"""The window tree as data: prune, collapse, name, match, compare and print it, and compare the text of fields.

Nothing here touches Windows: desk_tree.py reads the live tree and Desk (uia.py) acts on it."""
import difflib, re, unicodedata

from .browser import BROWSERS

MAX_NAME = 60
INTERACTIVE = {"button", "check box", "combo box", "edit", "hyperlink", "list item", "menu item",
               "radio button", "slider", "spinner", "tab item", "tree item", "data item",
               "split button", "document", "header item"}
ROW_CONTROLS = {"button", "check box", "combo box", "edit", "hyperlink", "menu item", "radio button", "slider",
                "spinner", "split button"}  # what can be used inside a list or table row
_BTN = {"new_tab": ("nueva pestaña", "new tab"), "reload": ("volver a cargar", "reload"),
        "back": ("volver", "back"), "forward": ("adelante", "forward"), "close": ("cerrar", "close")}
DROP = {"scroll bar", "thumb", "separator", "tool tip"}
CANVAS_ROLES = {"pane", "custom", "image", "document", "group"}
CONTAINERS = {"pane", "tool bar", "tab", "group", "custom", "menu bar", "status bar", "title bar",
              "list", "tree", "table", "header", "window"}
RISKY = re.compile(r"\b(enviar|send|comprar|buy|pagar|pay|purchase|checkout|eliminar|delete|remove|"
                   r"instalar|install|permitir|allow|transferir|transfer|place order|suscribir|subscribe|"
                   r"publicar|publish)\b", re.I)
# closing a notice does nothing, whatever it reports ("Close notification Publish successful"). Only a bare notice or one
# that ends in a known result: any other text could be one more thing that the button does.
DISMISS = re.compile(r"\s*(cerrar|close|dismiss|descartar)\s+(la\s+|el\s+|the\s+)?(notificaci[oó]n|notification|aviso|toast)"
                     r"(\s+\w+(\s+\w+)?\s+(successful|successfully|completed|failed|exitos[oa]|correctamente|completad[oa]))?"
                     r"\s*", re.I)
# Enter in these sends a message: type(enter=True) / key('enter') need run(..., confirm=True).
# Matched against the exe name and the window title (WhatsApp Web lives in a browser title).
CHAT_APPS = re.compile(r"discord|whatsapp|telegram|slack|teams|signal|messenger", re.I)
# their title names the site or the store app
TITLED_BY_APP = BROWSERS | {f"{n}.exe" for n in (
    "applicationframehost", "firefox", "librewolf", "waterfox", "zen", "floorp", "palemoon", "tor", "arc", "dia", "comet",
    "browser", "whale", "iridium", "ungoogled-chromium", "sidekick", "wavebox", "ferdium", "ferdi", "franz", "rambox", "beeper")}
# the button of a message box ("Send file" is another thing), and the text boxes that are never one
SEND = re.compile(r"\s*(send|enviar|mandar)(\s+(a\s+|the\s+|un\s+|el\s+)?(message|mensaje|now|ahora))?\s*(\([^)]*\))?\s*", re.I)
SEARCH = re.compile(r"\b(search|find|filter|buscar|b[uú]squeda|filtrar)\b", re.I)
SEND_BELOW = 60  # px from a message box down to the Send button under it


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


def is_gone(err):
    """UIA's "element not available": the window or element was closed. Windows words it as a failed event."""
    return type(err).__name__ == "COMError" and bool(err.args) and err.args[0] == -2147220991


def is_chat(exe, title):
    """By its program; by the title only where that names the site or the store app: a document can be called anything."""
    return bool(CHAT_APPS.search(f"{exe} {title}" if not exe or exe.lower() in TITLED_BY_APP else exe))


def has_send(nodes):
    return any(n["role"] == "button" and SEND.fullmatch(n["name"] or "") for n in nodes)


def enter_sends(nodes, field=None):
    """Would Enter send a message in the window that shows `nodes`? field: the one that gets it, when it is known; else
    not when the keyboard is in another field, such as the search box or the address bar."""
    boxes = {n["rid"] for n in chat_boxes(nodes)}
    if field is not None:
        return field["rid"] in boxes
    return bool(boxes) and not any(n["focused"] and n["rid"] not in boxes and n["role"] in ("edit", "combo box") for n in nodes)


def chat_boxes(nodes):
    """The text boxes of a window that look like the one of a chat, whatever it is called: a Send button at the right of
    the box, or right under it when the page has no other box (a contact form has more)."""
    sends = [n["rect"] for n in nodes if n["role"] == "button" and SEND.fullmatch(n["name"] or "")]
    if not sends:
        return []
    boxes = [n for n in nodes if (n["role"] == "edit" or n.get("editable")) and not SEARCH.search(n["name"] or "")]
    pages = [n["rect"] for n in nodes if n["role"] == "document" and n["rect"][3] > n["rect"][1]]
    if pages:  # the address bar is not in the page
        boxes = [n for n in boxes if any(y0 <= (n["rect"][1] + n["rect"][3]) / 2 <= y1 for _, y0, _, y1 in pages)]

    def beside(box, send):
        return send[0] + send[2] > box[0] + box[2] and send[1] < box[3] and send[3] > box[1]

    def under(box, send):
        return send[0] < box[2] and send[2] > box[0] and box[1] <= send[1] <= box[3] + SEND_BELOW

    out = [n for n in boxes if any(beside(n["rect"], s) for s in sends)]
    if not out and len(boxes) == 1:
        box = boxes[0]["rect"]  # (0, 0, 0, 0) in winhands' own browser, which gives no positions
        out = [n for n in boxes if not any(box) or any(under(box, s) for s in sends)]
    return out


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


def is_address_bar(rec):
    # "frame": it belongs to the browser, not to the page ("Email address")
    return rec.get("role") == "edit" and rec.get("frame", True) and any(
        k in (rec.get("name") or "").lower() for k in ("direcciones", "address", "search bar", "url"))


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
    return any(n["role"] == "tab item" or (n["role"] == "edit" and is_address_bar(n)) for n in nodes)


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

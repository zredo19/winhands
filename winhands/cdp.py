"""winhands' own background browser: an invisible Brave/Chrome/Edge that winhands starts and drives over CDP.

Why its own browser: Chromium 136+ refuses remote debugging on the user's own profile, and the chrome://inspect
opt-in asks "Allow remote debugging?" on every new connection. So winhands never connects to the user's browsers.
It starts the installed Brave/Chrome/Edge with a separate, persistent profile (~/.winhands/browser/<kind>) in
headless mode: no window, no taskbar button, no focus change, no sound, its own clipboard. Logins persist in that
profile: a site that needs one is signed in once, by the user, in a visible window (browser(show=True)); then the
work goes back to the invisible browser (browser(show=False)).

CDP over a localhost WebSocket (stdlib only). Accessibility tree across frames and cross-origin iframes, spliced
where each <iframe> sits; trusted input (Input.dispatchMouseEvent / dispatchKeyEvent / insertText) at points a hit
test proved land on the element, after checking the element still is what the snapshot said; screenshots, JS,
file uploads. Same snapshot ids, diff and guards (denylist, risky clicks, Enter in chats) as winhands.uia.
"""
import base64, functools, io, json, os, pathlib, re, socket, struct, subprocess, time, urllib.parse, urllib.request

from . import vision
from .common import (ACTED_LATELY, BLANK_WAIT, EXACT_WAIT, GuardBlocked, NON_RISKY_CLICK_ROLES, OPEN_WAIT, SHOW_UP,
                     StaleTarget, presses_enter)
from .tree import (INTERACTIVE, Registry, _clip, all_nodes, collapse_lists, diff, enter_sends, flatten, is_chat, is_exact, is_loose,
                   loose_hits, node_line, render, risky, same_element, similar_nodes)

KINDS = ("brave", "chrome", "edge")
BROWSER_EXES = {
    "brave": [r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
              r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe")],
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
               os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")],
    "edge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
             r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}
HOME = pathlib.Path(os.environ.get("WINHANDS_BROWSER_HOME") or pathlib.Path.home() / ".winhands" / "browser")
LANG = os.environ.get("WINHANDS_BROWSER_LANG", "en-US")  # English UI: Power Apps formulas use "," then, not ";"
_size = re.match(r"(\d+)\D+(\d+)", os.environ.get("WINHANDS_BROWSER_SIZE", "1600x1000"))
VIEWPORT = (int(_size.group(1)), int(_size.group(2))) if _size else (1600, 1000)
MAX_NODES = 5000      # nodes kept per document (find() searches all of them)
MAX_TOTAL = 20000     # nodes kept per snapshot, all frames together
SHOW_LINES = 150      # lines observe() prints
DIFF_LINES = 40       # lines of the after-run diff
SETTLE = float(os.environ.get("WINHANDS_BROWSER_SETTLE", "0.1"))  # s a page gets to react before the diff
SIGNIN = re.compile(r"^https://(login\.microsoftonline\.com|login\.live\.com|login\.microsoft\.com|"
                    r"login\.windows\.net|account\.live\.com|accounts\.google\.com|github\.com/(login|session)|"
                    r"appleid\.apple\.com|[^/]*\.okta\.com|[^/]*\.auth0\.com|login\.salesforce\.com)", re.I)
_BLANK = re.compile(r"^(about:|chrome:|brave:|edge:|chrome-error:|chrome-search:|$)", re.I)

_ROLE_MAP = {
    "rootwebarea": "document", "webarea": "document", "document": "document",
    "button": "button", "togglebutton": "button", "menubutton": "button", "popupbutton": "button",
    "textbox": "edit", "searchbox": "edit", "textarea": "edit", "textfield": "edit",
    "combobox": "combo box", "comboboxgrouping": "combo box", "comboboxmenubutton": "combo box",
    "comboboxselect": "combo box", "listbox": "list", "menulistpopup": "list",
    "link": "hyperlink",
    "menuitem": "menu item", "menuitemcheckbox": "menu item", "menuitemradio": "menu item",
    "menu": "menu", "menubar": "menu bar",
    "tab": "tab item", "tablist": "tab", "tabpanel": "pane",
    "tree": "tree", "treeitem": "tree item", "treegrid": "table",
    "checkbox": "check box", "switch": "check box", "radio": "radio button", "radiogroup": "group",
    "slider": "slider", "spinbutton": "spinner",
    "option": "list item", "menulistoption": "list item", "listitem": "list item", "list": "list",
    "listboxoption": "list item",
    "gridcell": "data item", "cell": "data item", "row": "data item", "table": "table", "grid": "table",
    "columnheader": "header item", "rowheader": "header item",
    "statictext": "text", "heading": "text", "paragraph": "text", "label": "text", "labeltext": "text",
    "dialog": "dialog", "alertdialog": "dialog", "alert": "text", "status": "text",
    "toolbar": "tool bar", "navigation": "pane", "main": "pane", "region": "pane", "banner": "pane",
    "contentinfo": "pane", "complementary": "pane", "search": "pane", "article": "pane", "section": "pane",
    "form": "group", "group": "group", "genericcontainer": "pane", "iframe": "pane", "iframepresentational": "pane",
    "image": "image", "img": "image", "canvas": "pane", "figure": "group",
}
_LEAF_DROP = {"inlinetextbox", "linebreak", "scrollbar", "listmarker"}
_UNWRAP_ROLES = {"none", "presentation", "generic", "div", "span", "ignored"}
_ROLE_ALIAS = {"textbox": "edit", "input": "edit", "textfield": "edit", "field": "edit", "link": "hyperlink",
               "option": "listitem", "radio": "radiobutton", "dropdown": "combobox", "select": "combobox",
               "heading": "text", "statictext": "text", "checkbox": "checkbox", "tab": "tabitem"}

_KEYS = {  # name -> (key, code, windowsVirtualKeyCode, text)
    "enter": ("Enter", "Enter", 13, "\r"), "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""), "esc": ("Escape", "Escape", 27, ""), "escape": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""), "back": ("Backspace", "Backspace", 8, ""),
    "del": ("Delete", "Delete", 46, ""), "delete": ("Delete", "Delete", 46, ""),
    "ins": ("Insert", "Insert", 45, ""), "insert": ("Insert", "Insert", 45, ""),
    "space": (" ", "Space", 32, " "),
    "up": ("ArrowUp", "ArrowUp", 38, ""), "down": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""), "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""), "end": ("End", "End", 35, ""),
    "pgup": ("PageUp", "PageUp", 33, ""), "pageup": ("PageUp", "PageUp", 33, ""),
    "pgdn": ("PageDown", "PageDown", 34, ""), "pagedown": ("PageDown", "PageDown", 34, ""),
    "capslock": ("CapsLock", "CapsLock", 20, ""), "menu": ("ContextMenu", "ContextMenu", 93, ""),
    "apps": ("ContextMenu", "ContextMenu", 93, ""), "contextmenu": ("ContextMenu", "ContextMenu", 93, ""),
    **{f"f{i}": (f"F{i}", f"F{i}", 111 + i, "") for i in range(1, 13)},
}
_PUNCT = {"-": ("Minus", 189), "=": ("Equal", 187), ",": ("Comma", 188), ".": ("Period", 190), "/": ("Slash", 191),
          ";": ("Semicolon", 186), "'": ("Quote", 222), "[": ("BracketLeft", 219), "]": ("BracketRight", 221),
          "\\": ("Backslash", 220), "`": ("Backquote", 192)}
_PUNCT_NAMES = {"minus": "-", "equal": "=", "comma": ",", "period": ".", "dot": ".", "slash": "/",
                "semicolon": ";", "quote": "'", "backslash": "\\", "backquote": "`"}
_MODS = {"alt": (1, "Alt", "AltLeft", 18), "ctrl": (2, "Control", "ControlLeft", 17),
         "meta": (4, "Meta", "MetaLeft", 91), "shift": (8, "Shift", "ShiftLeft", 16)}
_MOD_ALIAS = {"control": "ctrl", "lctrl": "ctrl", "rctrl": "ctrl", "lalt": "alt", "ralt": "alt", "win": "meta",
              "lwin": "meta", "rwin": "meta", "cmd": "meta", "lshift": "shift", "rshift": "shift"}

# JS run on an element (`this`) with the hit-tested node `h`: does a click there reach the element? Inside it (shadow
# DOM included), a <label> of it, or an ancestor when the element itself lets clicks through (pointer-events: none).
_JS_REACHES = ("function(h){const t=this.nodeType===3?this.parentNode:this;"
               "for(let n=h;n;n=n.parentNode||n.host){if(n===t)return true;if(n.tagName==='LABEL'&&n.control===t)return true}"
               "if(t&&t.nodeType===1&&getComputedStyle(t).pointerEvents==='none'){"
               "for(let n=t;n;n=n.parentNode||n.host){if(n===h)return true}}return false}")
# ... is the page's focus on the element or inside it (1), and is the focused node a text field (2)?
_JS_FOCUS = ("function(){let a=document.activeElement;"
             "while(a&&a.shadowRoot&&a.shadowRoot.activeElement)a=a.shadowRoot.activeElement;"
             "if(!a)return 0;const t=this.nodeType===3?this.parentNode:this;let i=0;"
             "for(let n=a;n;n=n.parentNode||n.host){if(n===t){i=1;break}}"
             "const e=a.isContentEditable||a.tagName==='TEXTAREA'||(a.tagName==='INPUT'&&"
             "!/^(button|submit|reset|checkbox|radio|file|image|color|range|hidden)$/i.test(a.type));"
             "return i+(e&&!a.readOnly&&!a.disabled?2:0)}")
# page-level: what has the keyboard focus? 'edit' | 'frame' (a cross-origin iframe) | its tag | ''
_JS_ACTIVE = ("(()=>{let a=document.activeElement;for(let i=0;a&&i<20;i++){"
              "if(a.shadowRoot&&a.shadowRoot.activeElement){a=a.shadowRoot.activeElement;continue}"
              "if(a.tagName==='IFRAME'||a.tagName==='FRAME'){let d=null;try{d=a.contentDocument}catch(e){}"
              "if(d&&d.activeElement){a=d.activeElement;continue}return 'frame'}break}if(!a)return '';"
              "const e=a.isContentEditable||a.tagName==='TEXTAREA'||(a.tagName==='INPUT'&&"
              "!/^(button|submit|reset|checkbox|radio|file|image|color|range|hidden)$/i.test(a.type));"
              "return e&&!a.readOnly&&!a.disabled?'edit':(a.tagName||'').toLowerCase()})()")
# two painted frames (the timer: a tab that does not paint)
_JS_PAINT = ("new Promise(r=>{const t=setTimeout(()=>r(0),150);"
             "requestAnimationFrame(()=>requestAnimationFrame(()=>{clearTimeout(t);r(1)}))})")
_JS_TAG = "function(){return (this.tagName||'').toLowerCase()+(this.type?':'+this.type:'')}"
_JS_DESCRIBE = ("function(){const e=this.nodeType===1?this:this.parentElement;if(!e)return '';"
                "const l=e.getAttribute('aria-label')||e.getAttribute('title')||(e.innerText||'').trim();"
                "return e.tagName.toLowerCase()+(e.id?'#'+e.id:'')+(l?' \"'+l.slice(0,40)+'\"':'')}")
_JS_SELECT = ("function(v){const s=this.tagName==='OPTION'?this.parentElement.closest('select'):this;"
              "if(!s||s.tagName!=='SELECT')return 'not a select';"
              "const o=this.tagName==='OPTION'?this:[...s.options].find(o=>o.text.trim()===v||o.value===v)"
              "||[...s.options].find(o=>o.text.toLowerCase().includes(String(v).toLowerCase()));"
              "if(!o)return 'no option '+JSON.stringify(v)+' in: '+[...s.options].map(o=>o.text.trim()).join(' | ');"
              "s.value=o.value;o.selected=true;s.dispatchEvent(new Event('input',{bubbles:true}));"
              "s.dispatchEvent(new Event('change',{bubbles:true}));return 'ok'}")
_JS_CLICK = ("function(){const t=this.nodeType===3?this.parentElement:this;"
             "t.scrollIntoView({block:'center',inline:'center'});t.click()}")
_JS_COPY_EL = ("function(){const e=this.nodeType===9?(this.body||this.documentElement):"
               "(this.nodeType===1?this:this.parentElement);if(!e)return '';"
               "if(e.tagName==='INPUT'||e.tagName==='TEXTAREA'||e.tagName==='SELECT')return String(e.value??'');"
               "return String(e.innerText??e.textContent??'')}")
_JS_COPY_ACTIVE = ("(()=>{let d=document,a=d.activeElement;for(let i=0;a&&i<20;i++){"
                   "if(a.shadowRoot&&a.shadowRoot.activeElement){a=a.shadowRoot.activeElement;continue}"
                   "if(a.tagName==='IFRAME'||a.tagName==='FRAME'){let cd=null;try{cd=a.contentDocument}catch(e){}"
                   "if(cd&&cd.activeElement){d=cd;a=cd.activeElement;continue}break}break}"
                   "const sel=(d.defaultView||window).getSelection?.()?.toString()||'';if(sel)return sel;"
                   "if(a&&(a.tagName==='INPUT'||a.tagName==='TEXTAREA'||a.tagName==='SELECT'))return String(a.value??'');"
                   "if(a&&a.isContentEditable)return String(a.innerText??a.textContent??'');return ''})()")


class CDPError(RuntimeError):
    """The browser answered a CDP command with an error."""

    def __init__(self, method, err):
        self.method, self.code = method, err.get("code")
        self.message = err.get("message", str(err)) + (f" ({err['data']})" if err.get("data") else "")
        super().__init__(f"CDP {method}: {self.message}")


class Interrupted(Exception):
    """A CDP call stopped waiting because something it can not finish without (a page dialog) showed up.
    sent=False: it was not even sent (the dialog was already up)."""

    def __init__(self, method, sent=True):
        super().__init__(method)
        self.method, self.sent = method, sent


class PageDialog(RuntimeError):
    """A page dialog (confirm/prompt/beforeunload) blocks the tab until dialog() answers it."""


class Covered(Exception):
    """Something else (an overlay, a dialog, a tooltip) is on top of the element at every point tried."""


# ---------- pure helpers (unit tested) ----------

def parse_active_port(text):
    """Chromium's DevToolsActivePort file -> (port, ws_path) or None."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2 or not lines[0].isdigit() or not lines[1].startswith("/"):
        return None
    return int(lines[0]), lines[1]


def parse_ws_url(url):
    """ws://host:port/path -> (host, port, path)."""
    m = re.match(r"^wss?://([^/:]+):(\d+)(/.*)$", url.strip())
    if not m:
        raise ValueError(f"invalid CDP WebSocket URL: {url!r}")
    return m.group(1), int(m.group(2)), m.group(3)


def _split_spec(spec):
    s = str(spec)
    parts = [p.strip().lower() for p in s.split("+")]
    if s.endswith("+"):  # "ctrl++", "+"
        parts = [p for p in parts if p] + ["+"]
    parts = [p for p in parts if p]
    if not parts:
        raise ValueError(f"empty key spec: {spec!r}")
    mods = []
    for m in parts[:-1]:
        m = _MOD_ALIAS.get(m, m)
        if m not in _MODS:
            raise ValueError(f"unknown modifier {m!r} in {spec!r}")
        if m not in mods:
            mods.append(m)
    return mods, parts[-1]


def parse_key_spec(spec):
    """'ctrl+shift+z' / 'enter' / 'a' -> Input.dispatchKeyEvent parameters of the main key. Like a real keyboard on
    Windows: Ctrl/Alt/Win combos carry no text (the page's own key handling does ctrl+a/c/v/x/z/y)."""
    mods, main = _split_spec(spec)
    bit = sum(_MODS[m][0] for m in mods)
    main = _PUNCT_NAMES.get(main, main)
    if main in _KEYS:
        key, code, vk, text = _KEYS[main]
    elif len(main) == 1:
        key = main.upper() if (bit & 8) and main.isalpha() else main
        if "a" <= main <= "z":
            code, vk = f"Key{main.upper()}", ord(main.upper())
        elif "0" <= main <= "9":
            code, vk = f"Digit{main}", ord(main)
        elif main in _PUNCT:
            code, vk = _PUNCT[main]
        else:
            code, vk = "", 0
        text = key
    else:
        raise ValueError(f"unknown key {main!r} in {spec!r}")
    if bit & (1 | 2 | 4):
        text = ""
    ev = {"key": key, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": bit}
    if code:
        ev["code"] = code
    if text:
        ev["text"] = ev["unmodifiedText"] = text
    return ev


def key_events(spec):
    """Full Input.dispatchKeyEvent sequence of a chord: modifiers down, key down/up, modifiers up."""
    mods, _ = _split_spec(spec)
    ev = parse_key_spec(spec)
    out, bit = [], 0
    for m in mods:
        b, key, code, vk = _MODS[m]
        bit |= b
        out.append({"type": "rawKeyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk, "modifiers": bit})
    out.append({"type": "keyDown" if ev.get("text") else "rawKeyDown", **ev})
    out.append({"type": "keyUp", **{k: v for k, v in ev.items() if k not in ("text", "unmodifiedText")}})
    for m in reversed(mods):
        b, key, code, vk = _MODS[m]
        bit &= ~b
        out.append({"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk, "modifiers": bit})
    return out


def char_events(ch):
    """keyDown/keyUp of one typed character (type(..., keys=True))."""
    name = "space" if ch == " " else ch.lower() if ch.isascii() and ch.isalnum() else ch if ch in _PUNCT else None
    ev = parse_key_spec(name) if name else {"key": ch, "windowsVirtualKeyCode": 0, "nativeVirtualKeyCode": 0,
                                             "modifiers": 0}
    ev.update(key=ch, text=ch, unmodifiedText=ch)
    return [{"type": "keyDown", **ev},
            {"type": "keyUp", **{k: v for k, v in ev.items() if k not in ("text", "unmodifiedText")}}]


def _ax_val(obj):
    return obj.get("value") if isinstance(obj, dict) else None


def _ax_props(raw):
    return {p["name"]: _ax_val(p.get("value")) for p in raw.get("properties") or [] if "name" in p}


def ax_role_name(raw):
    """(winhands role, name) of a raw CDP AXNode: the identity a snapshot id stands for."""
    role_raw = str(_ax_val(raw.get("role")) or "").lower()
    return _ROLE_MAP.get(role_raw, role_raw or "pane"), " ".join(str(_ax_val(raw.get("name")) or "").split())


def _doc_node(rid, name, kids, session_id, frame_id):
    return {"rid": rid, "role": "document", "name": name, "value": "", "rect": (0, 0, 0, 0), "focused": False,
            "enabled": True, "selected": None, "checked": None, "expanded": None, "settable": False,
            "scrollable": False, "invoke": False, "backend_id": None, "session_id": session_id,
            "frame_id": frame_id, "children": kids}


_TRI = {"true": "on", True: "on", "false": "off", False: "off", "mixed": "mixed"}


def build_ax_tree(raw_nodes, session_id="", frame_id="", max_nodes=MAX_NODES, owners=(), collapse=True):
    """Accessibility.getFullAXTree nodes of one document -> pruned winhands tree (role/name/value/state; ids bound to
    DOM nodes). owners: backend ids of <iframe> elements whose documents come as separate trees: each becomes a
    {"role": "frame-ref", "ref": backend id} placeholder that splice_frames() fills."""
    if not raw_nodes:
        return None
    by_id = {n["nodeId"]: n for n in raw_nodes if "nodeId" in n}
    root_raw = next((n for n in raw_nodes if not n.get("parentId")), raw_nodes[0])
    budget = [max_nodes]
    owners = set(owners or ())
    sid = session_id or "main"

    def convert(nid, depth=0):
        raw = by_id.get(nid)
        if not raw or depth > 400:
            return []
        bid = raw.get("backendDOMNodeId")
        if bid is not None and bid in owners:
            return [{"role": "frame-ref", "ref": bid, "name": "", "value": "", "children": []}]
        if budget[0] <= 0:
            return []
        role_raw = str(_ax_val(raw.get("role")) or "").lower()
        if role_raw in _LEAF_DROP:
            return []
        child_ids = raw.get("childIds") or []
        # a box to write in that the page declares no role for: only its outer element counts
        box = (role_raw in _UNWRAP_ROLES and not raw.get("ignored") and bool(_ax_props(raw).get("editable"))
               and not _ax_props(by_id.get(raw.get("parentId")) or {}).get("editable"))
        if (raw.get("ignored") or role_raw in _UNWRAP_ROLES) and not box:
            out = []
            for cid in child_ids:
                out.extend(convert(cid, depth + 1))
            return out
        role, name = ax_role_name(raw)
        val = _ax_val(raw.get("value"))
        val_s = "" if val is None else " ".join(str(val).split())
        props = _ax_props(raw)
        if not val_s and props.get("url") and role == "hyperlink":
            val_s = str(props["url"])
        kids = []
        for cid in child_ids:
            for k in convert(cid, depth + 1):
                prev = kids[-1] if kids else None
                if (prev and k["role"] == "text" and not k["children"] and prev["role"] == "text"
                        and not prev["children"] and len(prev["name"]) < 180 and k["name"]):
                    prev["name"] += " · " + k["name"]
                else:
                    kids.append(k)
        if name and role != "text":  # a named control repeats its own label as a text child: drop it
            kids = [k for k in kids if not (k["role"] == "text" and not k["children"] and k["name"] == name)]
        disabled = bool(props.get("disabled"))
        focused = bool(props.get("focused"))
        selected = props.get("selected") if isinstance(props.get("selected"), bool) else None
        expanded = props.get("expanded") if isinstance(props.get("expanded"), bool) else None
        checked = _TRI.get(props.get("checked"))
        if checked is None and role_raw in ("togglebutton", "switch") and props.get("pressed") is not None:
            checked = _TRI.get(props.get("pressed"))
        settable = role in ("edit", "combo box", "spinner") and not props.get("readonly") and not disabled
        if role in ("pane", "group", "text") and not name and not val_s and not focused and not box:
            return kids
        if not name and not val_s and not kids and role not in INTERACTIVE and not focused and not box:
            return []
        if role == "document" and depth:
            role = "pane"  # an inner document that is not a frame root (embedded objects)
        budget[0] -= 1
        rid = ("cdp", sid, frame_id or "root", bid if bid is not None else nid)
        return [{"rid": rid, "role": role, "name": name, "value": val_s, "rect": (0, 0, 0, 0), "focused": focused,
                 "enabled": not disabled, "selected": selected, "checked": checked, "expanded": expanded,
                 "settable": settable, "scrollable": False, "invoke": False, "backend_id": bid,
                 "session_id": session_id, "frame_id": frame_id, "children": kids, **({"editable": True} if box else {})}]

    built = convert(root_raw["nodeId"])
    if len(built) == 1 and built[0]["role"] == "document":
        doc = built[0]
    else:
        name = " ".join(str(_ax_val(root_raw.get("name")) or "").split())
        doc = _doc_node(("cdp", sid, frame_id or "root", "doc"), name, built, session_id, frame_id)
    return collapse_lists(doc) if collapse else doc


def splice_frames(node, subs):
    """Replace frame-ref placeholders with the documents of their frames (subs: backend id -> tree or None).
    Used entries are popped; placeholders without a document disappear."""
    kids = []
    for k in node["children"]:
        if k["role"] == "frame-ref":
            sub = subs.pop(k["ref"], None)
            if sub and (sub["children"] or sub["name"]):
                kids.append(splice_frames(sub, subs))
        else:
            kids.append(splice_frames(k, subs))
    node["children"] = kids
    return node


def _quad_box(q):
    xs, ys = q[0::2], q[1::2]
    return min(xs), min(ys), max(xs), max(ys)


def probe_points(box):
    """Points inside a box to try in order: centre first, then spread out (partly covered elements)."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    fr = ((.5, .5), (.5, .3), (.5, .7), (.3, .5), (.7, .5), (.2, .2), (.8, .8), (.2, .8), (.8, .2), (.1, .5), (.9, .5))
    seen, out = set(), []
    for fx, fy in fr:
        p = (round(x0 + w * fx, 1), round(y0 + h * fy, 1))
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def trivial_url(url):
    """Blank, browser-internal or sign-in pages: nothing of the agent's work to lose there."""
    return bool(_BLANK.match(url or "")) or bool(SIGNIN.match(url or ""))


# ---------- RFC 6455 localhost WebSocket client (stdlib only) ----------

def _mask(data, key):
    n = len(data)
    if not n:
        return b""
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(k, "little")).to_bytes(n, "little")


# Commands a renderer answers: while a page dialog is up its main thread waits for the answer, and so would they.
_RENDERER_BOUND = ("Runtime.", "DOM.", "Accessibility.", "Input.dispatch", "Input.insertText", "Emulation.",
                   "Page.getLayoutMetrics", "Page.getFrameTree", "Page.enable", "Page.captureScreenshot")


def _encode_ws_frame(opcode, payload):
    key = os.urandom(4)
    n = len(payload)
    hdr = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126)
        hdr += struct.pack("!H", n)
    else:
        hdr.append(0x80 | 127)
        hdr += struct.pack("!Q", n)
    return bytes(hdr) + key + _mask(payload, key)


class CDPClient:
    """Synchronous CDP JSON-RPC over one localhost WebSocket (flattened sessions share it). Events arriving while a
    call waits go to on_event. Reads use short socket timeouts so stop() (kill switch) and deadlines land fast, and a
    partial frame is never consumed: a timed-out call leaves the stream intact (its late answer is skipped)."""

    def __init__(self, host, port, path, timeout=5.0):
        self.host, self.port, self.path = host, port, path
        self.closed = False
        self.on_event = None
        self.stop = lambda: None
        self.guard = None      # () -> True while the page can not answer (a dialog is up): see call()
        self._id, self._frags = 0, []
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
                          .encode("ascii"))
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ConnectionError("the browser closed the connection during the CDP handshake")
                buf += chunk
        except OSError as e:
            self.close()
            raise ConnectionError(f"CDP handshake failed: {e}") from None
        head, rest = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
        if " 101" not in status:
            self.close()
            raise ConnectionError(f"CDP handshake rejected: {status}")
        self._buf = bytearray(rest)

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except Exception:
            pass

    def _send(self, opcode, payload):
        try:
            self.sock.settimeout(10)
            self.sock.sendall(_encode_ws_frame(opcode, payload))
        except OSError as e:
            self.closed = True
            raise ConnectionError(f"CDP connection lost: {e}") from None

    def _frame(self):
        """One complete frame from the buffer -> (fin, opcode, payload), else None (never eats a partial one)."""
        b = self._buf
        if len(b) < 2:
            return None
        n, off = b[1] & 0x7F, 2
        if n == 126:
            if len(b) < 4:
                return None
            n, off = struct.unpack_from("!H", b, 2)[0], 4
        elif n == 127:
            if len(b) < 10:
                return None
            n, off = struct.unpack_from("!Q", b, 2)[0], 10
        masked = b[1] & 0x80
        if masked:
            off += 4
        if len(b) < off + n:
            return None
        payload = bytes(b[off:off + n])
        if masked:
            payload = _mask(payload, bytes(b[off - 4:off]))
        fin, op = bool(b[0] & 0x80), b[0] & 0x0F
        del b[:off + n]
        return fin, op, payload

    def _message(self, deadline, what):
        while True:
            f = self._frame()
            if f is None:
                left = deadline - time.monotonic()
                self.stop()
                try:
                    self.sock.settimeout(max(0.0, min(0.25, left)))
                    chunk = self.sock.recv(1 << 20)
                except (socket.timeout, BlockingIOError, InterruptedError):
                    if left <= 0:
                        raise TimeoutError(f"CDP {what}: no answer in time") from None
                    continue
                except OSError as e:
                    self.closed = True
                    raise ConnectionError(f"CDP connection lost: {e}") from None
                if not chunk:
                    self.closed = True
                    raise ConnectionError("the browser closed the CDP connection")
                self._buf += chunk
                continue
            fin, op, payload = f
            if op == 8:
                self.closed = True
                raise ConnectionError("the browser closed the CDP connection")
            if op == 9:
                self._send(10, payload)
                continue
            if op == 10:
                continue
            self._frags.append(payload)
            if fin:
                data, self._frags = b"".join(self._frags), []
                return json.loads(data.decode("utf-8"))

    def _event(self, msg):
        if self.on_event:
            try:
                self.on_event(msg)
            except Exception:
                pass

    def call(self, method, params=None, session_id=None, timeout=10.0, until=None):
        """Send a command and wait for its answer. until(): checked after each event; True stops waiting
        (Interrupted), e.g. a page dialog that blocks the command until someone answers it. Without until, a
        renderer-bound command to a session uses self.guard() that way, and is not sent at all while it is true."""
        if self.closed:
            raise ConnectionError("CDP connection is closed")
        if until is None and session_id and self.guard and method.startswith(_RENDERER_BOUND):
            until = self.guard
            if until():
                raise Interrupted(method, sent=False)
        self._id += 1
        cid = self._id
        msg = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._send(1, json.dumps(msg).encode("utf-8"))
        deadline = time.monotonic() + timeout
        while True:
            m = self._message(deadline, f"{method} ({timeout:g}s)")
            if "id" not in m:
                self._event(m)
                if until is not None and until():
                    raise Interrupted(method)
            elif m["id"] == cid:
                if "error" in m:
                    raise CDPError(method, m["error"])
                return m.get("result", {})

    def pump(self, timeout=0.0):
        """Dispatch the events already waiting, and those arriving within timeout s."""
        if self.closed:
            return
        deadline = time.monotonic() + timeout
        while True:
            try:
                m = self._message(deadline, "events")
            except TimeoutError:
                return
            if "id" not in m:
                self._event(m)


# ---------- winhands' own browser process ----------

def _http_ws_url(port, timeout=0.5):
    """(host, port, path) of the browser endpoint answering on localhost:port, else None. No proxy."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        ws = data.get("webSocketDebuggerUrl")
        return parse_ws_url(ws) if ws else None
    except Exception:
        return None


def _port_open(host, port, timeout=0.15):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_exe(kind):
    return next((p for p in BROWSER_EXES.get(kind, ()) if p and os.path.isfile(p)), None)


def default_kind():
    """WINHANDS_BROWSER if installed, else the first installed of Brave, Chrome, Edge."""
    want = os.environ.get("WINHANDS_BROWSER", "").strip().lower()
    for k in ([want] if want in BROWSER_EXES else []) + list(KINDS):
        if find_exe(k):
            return k
    raise FileNotFoundError("no Brave, Chrome or Edge in their standard install folders (WINHANDS_BROWSER picks one)")


def chromium_major(exe):
    """Chromium major version of a browser exe: first field of its file version (Brave 158.1.100.59 -> 158), else
    of its version folder."""
    try:
        import win32api
        return win32api.GetFileVersionInfo(exe, "\\")["FileVersionMS"] >> 16
    except Exception:
        pass
    try:
        vers = [d.name for d in pathlib.Path(exe).parent.iterdir() if re.fullmatch(r"\d+(\.\d+){3}", d.name)]
        return max(int(v.split(".")[0]) for v in vers) if vers else None
    except OSError:
        return None


def user_agent(kind, major):
    """The UA the browser sends when it has a window: headless would say HeadlessChrome (sites treat it as a bot)."""
    ua = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          f"Chrome/{major}.0.0.0 Safari/537.36")
    return ua + f" Edg/{major}.0.0.0" if kind == "edge" else ua


def launch_args(exe, kind, pdir, headless=True, urls=(), major=None):
    args = [exe, f"--user-data-dir={pdir}", "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check", "--disable-blink-features=AutomationControlled",
            "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows", "--hide-crash-restore-bubble", f"--lang={LANG}"]
    if major:
        args.append(f"--user-agent={user_agent(kind, major)}")
    if headless:  # no window at all; never a sound or a permission prompt in the user's face
        args += ["--headless=new", f"--window-size={VIEWPORT[0]},{VIEWPORT[1]}", "--mute-audio",
                 "--deny-permission-prompts"]
    else:
        args.append("--new-window")
    return args + ([u for u in urls if u] or ["about:blank"])


def _profile_in_use(pdir):
    """True while a browser process holds the profile (Chromium keeps <profile>/lockfile open, no delete sharing)."""
    lock = pathlib.Path(pdir) / "lockfile"
    try:
        lock.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _kill_profile(pdir):
    """Last resort: terminate the processes started with this --user-data-dir (only ours: the path is ours)."""
    try:
        import win32com.client
        needle = f"--user-data-dir={pdir}".lower()
        wmi = win32com.client.GetObject("winmgmts:")
        q = ("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='brave.exe' OR Name='chrome.exe' "
             "OR Name='msedge.exe'")
        for p in wmi.ExecQuery(q):
            if needle in (p.CommandLine or "").lower():
                try:
                    os.kill(int(p.ProcessId), 9)
                except OSError:
                    pass
    except Exception:
        pass


class _Lock:
    """Cross-process lock file: two winhands sessions never start the same profile twice."""

    def __init__(self, path, timeout=45.0):
        self.path, self.timeout, self.fd = str(path), timeout, None

    def __enter__(self):
        end = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > 60:
                        os.remove(self.path)
                        continue
                except OSError:
                    pass
                if time.monotonic() > end:
                    raise TimeoutError("another winhands session is starting the browser") from None
                time.sleep(0.1)

    def __exit__(self, *exc):
        try:
            os.close(self.fd)
            os.remove(self.path)
        except OSError:
            pass


def _forget_session(pdir):
    """Delete the profile's saved session (the tabs it would restore on start). Only while it is not running."""
    for d in pdir.glob("*/Sessions"):
        for f in d.iterdir():
            try:
                f.unlink()
            except OSError:
                pass
    for f in [*pdir.glob("*/Current Session"), *pdir.glob("*/Current Tabs"), *pdir.glob("*/Last Session"),
              *pdir.glob("*/Last Tabs")]:
        try:
            f.unlink()
        except OSError:
            pass


def _spawn_detached(cmd, show=None):
    from .uia import Desk
    Desk._spawn(cmd, show=show)


_DEAD_PORTS = {}  # str(port_file) -> ((mtime_ns, size) of a DevToolsActivePort that did not answer, until when)
_SLOW_PORT_S = 3.0  # a browser that is running but did not answer (a heavy page) is asked again after this


class OwnBrowser:
    """One installed browser kind run on winhands' own profile (~/.winhands/browser/<kind>)."""

    def __init__(self, kind):
        self.kind = kind
        self.exe = find_exe(kind)
        if not self.exe:
            raise FileNotFoundError(f"{kind} is not installed in its standard folder")
        self.dir = HOME / kind

    @property
    def port_file(self):
        return self.dir / "DevToolsActivePort"

    @property
    def state_file(self):
        return self.dir / "winhands.json"

    def endpoint(self, cache_neg=True):
        """(host, port, path) when this profile's browser is running and answers CDP, else None."""
        pf = self.port_file
        try:
            st = pf.stat()
        except OSError:
            return None
        key, sig = str(pf), (st.st_mtime_ns, st.st_size)
        dead = _DEAD_PORTS.get(key)
        if cache_neg and dead and dead[0] == sig and time.monotonic() < dead[1]:
            return None
        if cache_neg and not _profile_in_use(self.dir):
            _DEAD_PORTS[key] = (sig, float("inf"))
            try:
                pf.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        try:
            parsed = parse_active_port(pf.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            return None
        if not parsed:
            return None
        ws = _http_ws_url(parsed[0])
        if ws and ws[2] == parsed[1]:
            _DEAD_PORTS.pop(key, None)
            return ws
        if cache_neg:
            _DEAD_PORTS[key] = (sig, time.monotonic() + _SLOW_PORT_S)
        return None

    def state(self):
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def launch(self, headless=True, urls=(), spawn=None, timeout=30.0):
        """Start it (or find it already started by another session) -> endpoint. At most one URL goes on its
        command line: Chromium's headless mode quits at once when given two or more (open the rest over CDP)."""
        urls = [u for u in urls if u][:1]
        self.dir.mkdir(parents=True, exist_ok=True)
        with _Lock(self.dir / "winhands.lock"):
            ep = self.endpoint(cache_neg=False)
            if ep:
                return ep
            end = time.monotonic() + 8
            while _profile_in_use(self.dir) and time.monotonic() < end:  # a closing instance still holds it, or
                time.sleep(0.2)                                          # it runs and is slow to answer
                ep = self.endpoint(cache_neg=False)
                if ep:
                    return ep
            if _profile_in_use(self.dir):
                raise RuntimeError(f"{self.dir} is in use by a {self.kind} without a debugging port (opened by hand?):"
                                   f" close that window first")
            self.port_file.unlink(missing_ok=True)
            _DEAD_PORTS.pop(str(self.port_file), None)
            _forget_session(self.dir)
            args = launch_args(self.exe, self.kind, self.dir, headless, urls, chromium_major(self.exe))
            self.state_file.write_text(json.dumps({"mode": "invisible" if headless else "visible",
                                                   "since": time.time()}), encoding="utf-8")
            (spawn or _spawn_detached)(subprocess.list2cmdline(args), show=None if headless else 1)
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                ep = self.endpoint(cache_neg=False)
                if ep:
                    return ep
                time.sleep(0.1)
        raise TimeoutError(f"{self.kind} did not start (no DevToolsActivePort in {self.dir})")

    def quit(self, cli=None, timeout=12.0):
        """Close it: Browser.close (graceful, saves cookies), then kill what is left. True if it was running."""
        ep = self.endpoint(cache_neg=False)
        if not ep:
            return False
        try:
            c = cli if (cli is not None and not cli.closed) else CDPClient(*ep)
            c.call("Browser.close", timeout=5)
        except Exception:
            pass
        end = time.monotonic() + timeout
        while time.monotonic() < end and (_port_open("127.0.0.1", ep[1], 0.1) or _profile_in_use(self.dir)):
            time.sleep(0.15)
        if _profile_in_use(self.dir) or _port_open("127.0.0.1", ep[1], 0.1):
            _kill_profile(self.dir)
            time.sleep(0.5)
        self.port_file.unlink(missing_ok=True)
        _DEAD_PORTS.pop(str(self.port_file), None)
        return True


# ---------- CDPDesk: the browser half of the REPL ----------

def _acting(fn):
    """A page dialog that blocks the tab part-way through an action: a clear error (what was not done), never a
    hang or a CDP timeout. The actions themselves handle a dialog that their own last input opened."""
    @functools.wraps(fn)
    def run(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except Interrupted:
            self._service()
            what = self._dialog_line() if self.dlg else "an alert (accepted)"
            raise PageDialog(f"{fn.__name__}() stopped part-way, nothing more was sent: {what}. "
                             "observe() before going on") from None
    return run


class CDPDesk:
    """Drives winhands' own invisible browser: tabs, accessibility snapshots with ids, verified input, shots, JS.
    Mirrors Desk's conventions (find/click/type/set_value/key/scroll/wait_for, StaleTarget, guards)."""

    def __init__(self, deny=(), spawn=None):
        self.deny = [d.lower() for d in deny]
        self.spawn = spawn
        self.kind = None
        self.mode = None         # "invisible" | "visible" (from the profile's winhands.json at connect time)
        self.cli = None
        self.active = None       # {"target_id", "session_id", "title", "url"}
        self.frames = {}         # cross-origin frame session -> {"target_id", "parent" session, "url", "ready"}
        self.dlg = None       # pending JavaScript dialog (Page.javascriptDialogOpening params + "_session")
        self.chooser = None      # Page.fileChooserOpened params + "_session"
        self.loaded = False      # Page.loadEventFired seen since the last navigation started
        self.notes = []          # things to report once (new tabs, a closed tab, accepted alerts)
        self.reg = Registry()
        self.flat, self.last, self.last_url = {}, {}, {}
        self.confirmed = False
        self._acted = False
        self._fresh_obs = None
        self.stop = lambda: None
        self.goals = {}          # tab -> URL the agent opened in it (what a sign-in page there leads back to)
        self._groups = set()
        self._dpr = None
        self._closing = None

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

    def _prune_tab(self, tid, still_open=False):
        if not tid:
            return
        self.reg.drop(tid)
        self.flat.pop(tid, None)
        self.last.pop(tid, None)  # its lines carry the ids just dropped: a diff would show the whole page as changed
        self.last_url.pop(tid, None)
        if not still_open:
            self.goals.pop(tid, None)

    # --- connection & browser lifecycle ---

    def _browser(self, kind=None):
        return OwnBrowser(kind or self.kind or default_kind())

    def _conn(self, launch=True, kind=None):
        """CDP connection to winhands' browser; starts it (invisible) when launch and it is not running."""
        if kind and self.kind and kind != self.kind:
            self._drop()
        if self.cli and not self.cli.closed:
            return self.cli
        self._drop()
        ob = self._browser(kind)
        ep = ob.endpoint()
        if not ep:
            if not launch:
                return None
            ep = ob.launch(headless=True, spawn=self.spawn)
        self.kind, self.mode = ob.kind, ob.state().get("mode") or "invisible"
        cli = CDPClient(*ep)
        cli.on_event = self._on_event
        cli.stop = lambda: self.stop()
        cli.guard = self._dialog_up
        self.cli = cli
        cli.call("Target.setDiscoverTargets", {"discover": True})
        for meth, prm in (("Browser.setDownloadBehavior", {"behavior": "allow", "eventsEnabled": False,
                                                            "downloadPath": str(pathlib.Path.home() / "Downloads")}),
                          ("Browser.grantPermissions", {"permissions": ["clipboardReadWrite",
                                                                        "clipboardSanitizedWrite"]})):
            if meth == "Browser.grantPermissions" and self.mode == "visible":
                continue  # a visible browser shares the user's clipboard: never touch it
            try:
                cli.call(meth, prm, timeout=5)
            except (CDPError, TimeoutError):
                pass
        return cli

    def _drop(self):
        """Forget the connection (tab sessions die with it; the browser keeps running)."""
        if self.cli:
            self.cli.close()
        self.cli, self.active, self.frames, self.dlg, self.chooser, self._dpr = None, None, {}, None, None, None
        self._fresh_obs = None

    def close(self):
        """Server exit: drop the connection; the browser keeps running (logins, open work) for the next session."""
        self._drop()

    def visible(self):
        return self.mode == "visible"

    def mode_line(self):
        return f"winhands' own {self.kind}, {'VISIBLE window' if self.visible() else 'invisible'}"

    # --- events ---

    def _dialog_up(self):
        return self.dlg is not None

    def _ours(self, sid):
        a = self.active
        return bool(a) and (sid == a["session_id"] or sid in self.frames)

    def _on_event(self, ev):
        m, p, sid = ev.get("method"), ev.get("params") or {}, ev.get("sessionId")
        a = self.active
        if m == "Target.attachedToTarget":
            info = p.get("targetInfo") or {}
            if info.get("type") == "iframe" and self._ours(sid):
                self.frames[p["sessionId"]] = {"target_id": info.get("targetId", ""), "parent": sid,
                                               "url": info.get("url", ""), "ready": False}
        elif m == "Target.detachedFromTarget":
            child = p.get("sessionId")
            if a and child == a["session_id"]:
                if child != self._closing:
                    self.notes.append(f'tab "{_clip(a["title"])}" was closed or crashed')
                self._prune_tab(a["target_id"])
                self.active, self.frames, self.dlg, self._fresh_obs = None, {}, None, None
            else:
                gone = {child}
                while True:
                    more = {s for s, f in self.frames.items() if f["parent"] in gone and s not in gone}
                    if not more:
                        break
                    gone |= more
                for s in gone:
                    self.frames.pop(s, None)
                if self.dlg and self.dlg.get("_session") in gone:
                    self.dlg = None
        elif m == "Target.targetCreated":
            info = p.get("targetInfo") or {}
            if a and info.get("type") == "page" and info.get("openerId") == a["target_id"]:
                self.notes.append(f'the page opened a new tab {info["targetId"][:8]} ({_clip(info.get("url", ""), 70)}):'
                                  f' tab("{info["targetId"][:8]}") works in it')
        elif m == "Target.targetInfoChanged":
            info = p.get("targetInfo") or {}
            if a and info.get("targetId") == a["target_id"]:
                a["title"], a["url"] = info.get("title", a["title"]), info.get("url", a["url"])
            for f in self.frames.values():
                if f["target_id"] == info.get("targetId"):
                    f["url"] = info.get("url", f["url"])
        elif self._ours(sid):
            if m == "Page.javascriptDialogOpening":
                self.dlg = {**p, "_session": sid}
            elif m == "Page.javascriptDialogClosed":
                self.dlg = None
            elif m == "Page.loadEventFired" and sid == a["session_id"]:
                self.loaded = True
            elif m == "Page.fileChooserOpened":
                self.chooser = {**p, "_session": sid}
            elif m == "Inspector.targetCrashed" and sid == a["session_id"]:
                self.notes.append(f'tab "{_clip(a["title"])}" crashed: reload() it')

    def _auto_attach(self, sid):
        """Cross-origin iframes of session sid attach to us as their own sessions (and theirs, recursively)."""
        prm = {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}
        try:
            self.cli.call("Target.setAutoAttach", {**prm, "filter": [{"type": "iframe"}]}, session_id=sid, timeout=5)
        except CDPError:
            self.cli.call("Target.setAutoAttach", prm, session_id=sid, timeout=5)

    def _service(self):
        """Housekeeping before acting: drain events, wire new cross-origin frames, accept plain alerts."""
        cli = self.cli
        cli.pump(0)
        for osid, f in list(self.frames.items()):
            if f["ready"]:
                continue
            f["ready"] = True
            for step in (lambda: self._auto_attach(osid),
                         lambda: cli.call("Page.enable", session_id=osid, timeout=3),
                         lambda: cli.call("Emulation.setFocusEmulationEnabled", {"enabled": True},
                                          session_id=osid, timeout=3)):
                try:
                    step()
                except (CDPError, TimeoutError):
                    pass
                except Interrupted:  # a page dialog is up: wire it once that is answered
                    f["ready"] = False
                    break
        if self.dlg and self.dlg.get("type") == "alert" and self.active:
            msg = self.dlg.get("message", "")
            try:
                cli.call("Page.handleJavaScriptDialog", {"accept": True}, session_id=self.dlg["_session"])
            except CDPError:
                pass
            self.dlg = None
            self.notes.append(f"the page showed an alert (accepted): {_clip(msg, 120)}")

    # --- tabs ---

    def _pages(self, launch=True):
        cli = self._conn(launch=launch)
        if not cli:
            return []
        infos = cli.call("Target.getTargets", timeout=5).get("targetInfos", [])
        return [t for t in infos if t.get("type") == "page"
                and not t.get("url", "").startswith(("devtools://", "chrome-extension://"))]

    def _guard_tab(self, title, url):
        hay = f"{title} {url}".lower()
        hit = next((d for d in self.deny if d in hay), None)
        if hit:
            raise PermissionError(f"tab {title!r} ({url}) matches the denylist ({hit!r})")

    def _chat_guard(self, field=None):
        """field: (id, name, role) of the field that gets the Enter, when the call names one."""
        a = self.active
        if self.confirmed or not a:
            return
        asks = is_chat("", f"{a['title']} {a['url']}")
        if not asks:
            rec = self._rec(*field) if field else None
            asks = enter_sends(self._read_page()[1], rec)  # read now: the page may have changed since the last look
        if asks:
            raise GuardBlocked(f"Enter would send a message in {a['title']!r}: ask the user, then run(..., confirm=True)")

    def running(self):
        """Is winhands' browser up (without starting it)?"""
        try:
            return bool(self.cli and not self.cli.closed) or bool(self._browser().endpoint())
        except FileNotFoundError:
            return False

    def tabs(self):
        """Tabs of winhands' browser (never the user's own browsers)."""
        items = self._pages(launch=False) if self.running() else []
        if not self.cli:
            return "(winhands' browser is not running: browser(url) starts it, invisible)"
        cur = self.active["target_id"] if self.active else None
        lines = [f'[{i}] tab={t["targetId"][:8]} "{_clip(t.get("title", ""))}" — {_clip(t.get("url", ""), 90)}'
                 + (" *attached*" if t["targetId"] == cur else "") for i, t in enumerate(items)]
        return f"{self.mode_line()}:\n" + ("\n".join(lines) or "(no tabs)")

    def _find_tab(self, items, target):
        if isinstance(target, int) and not isinstance(target, bool):
            return items[target] if 0 <= target < len(items) else None
        q = str(target).strip()
        if q.lower().startswith("tab:"):
            q = q[4:].strip()
        ql = q.lower()
        if not ql:
            return None
        for t in items:
            if t["targetId"].lower().startswith(ql):
                return t
        for key in ("title", "url"):
            for t in items:
                if ql in t.get(key, "").lower():
                    return t
        return None

    def match_tab(self, target):
        """Tab of winhands' browser matching target (title/url/id text), without starting the browser; else None."""
        if not self.running():
            return None
        try:
            return self._find_tab(self._pages(launch=False), target)
        except (ConnectionError, TimeoutError, CDPError):
            return None

    def tab(self, target=None):
        """Attach to a tab of winhands' browser by index, id prefix, title or URL text; tab(None) = desktop mode."""
        if target is None:
            self.detach_active()
            return "browser tab detached: helpers act on desktop windows again"
        if not self.running():
            raise LookupError("winhands' browser is not running: browser(url) starts it (invisible)")
        items = self._pages(launch=False)
        hit = self._find_tab(items, target)
        if not hit:
            raise LookupError(f"no tab matching {target!r}\n{self.tabs()}")
        return self.attach(hit)

    def attach(self, info):
        """Route the helpers to this tab (Target info dict)."""
        cli = self.cli
        title, url = info.get("title", ""), info.get("url", "")
        self._guard_tab(title, url)
        if self.active and self.active["target_id"] == info["targetId"]:
            return self._tab_line()
        prev_tid = self.active["target_id"] if self.active else None
        self.detach_active()
        if prev_tid and prev_tid != info["targetId"]:
            self._prune_tab(prev_tid, still_open=True)
        sid = cli.call("Target.attachToTarget", {"targetId": info["targetId"], "flatten": True})["sessionId"]
        tid = info["targetId"]
        self.active = {"target_id": tid, "session_id": sid, "title": title, "url": url}
        self.frames, self.dlg, self.chooser, self._dpr = {}, None, None, None
        self._prune_tab(tid, still_open=True)  # ids of an older session's snapshot are no longer actionable
        for step in (lambda: cli.call("Page.enable", session_id=sid, timeout=5),
                     lambda: cli.call("Emulation.setFocusEmulationEnabled", {"enabled": True}, session_id=sid,
                                      timeout=5),
                     lambda: self._auto_attach(sid)):
            try:
                step()
            except (CDPError, TimeoutError):
                pass
        if not self.visible():
            try:  # invisible browser: make it the shown tab of its (non-existent) window: rendering, timers
                cli.call("Page.bringToFront", session_id=sid, timeout=3)
            except (CDPError, TimeoutError):
                pass
        cli.pump(0.05)
        self._service()
        return self._tab_line()

    def detach_active(self):
        """Stop routing helpers to the browser tab (it stays open)."""
        a = self.active
        self.active, self.frames, self.dlg, self.chooser, self._fresh_obs = None, {}, None, None, None
        if a and self.cli and not self.cli.closed:
            try:
                self.cli.call("Target.detachFromTarget", {"sessionId": a["session_id"]}, timeout=2)
            except Exception:
                pass

    def _tab_line(self):
        a = self.active
        return f'tab={a["target_id"][:8]} "{_clip(a["title"])}" — {_clip(a["url"], 100)} ({self.mode_line()})'

    def _act(self, allow_dialog=False):
        """(client, tab session) of the attached tab, after housekeeping; reconnects a dropped socket. A page dialog
        waiting for an answer blocks the page: everything but observe()/dialog() refuses until it is answered."""
        if not self.active:
            raise LookupError("no browser tab attached: browser(url) or tab(...) first")
        if not self.cli or self.cli.closed:
            tid = self.active["target_id"]
            self._drop()
            if not self._conn(launch=False):
                raise ConnectionError("winhands' browser is closed: browser(url) starts it again")
            hit = next((t for t in self._pages(launch=False) if t["targetId"] == tid), None)
            if not hit:
                raise ConnectionError("the attached tab is gone (the browser restarted): tabs() / browser(url)")
            self.attach(hit)
        self._service()
        if not self.active:
            raise LookupError("the attached tab closed: tabs() lists what is open")
        if self.dlg and not allow_dialog:
            raise PageDialog(self._dialog_line())
        return self.cli, self.active["session_id"]

    def _refresh_meta(self):
        try:
            info = self.cli.call("Target.getTargetInfo", {"targetId": self.active["target_id"]},
                                 timeout=3).get("targetInfo", {})
            self.active["title"] = info.get("title", self.active["title"])
            self.active["url"] = info.get("url", self.active["url"])
        except (CDPError, TimeoutError):
            pass

    def _wait_load(self, timeout):
        end = time.monotonic() + timeout
        while not self.loaded and time.monotonic() < end and self.active and not self.dlg:
            self.cli.pump(min(0.2, max(0.0, end - time.monotonic())))
        if self.active:
            self._refresh_meta()

    def _work_at_risk(self):
        """Tabs holding real pages: restarting or closing the browser reloads them (unsaved edits are lost)."""
        try:
            return [t for t in self._pages(launch=False)  # trivial_url already excludes blank and sign-in pages
                    if not trivial_url(t.get("url", ""))]
        except (ConnectionError, TimeoutError, CDPError):
            return []

    def browser(self, url=None, kind=None, show=None, close=False):
        """Start/attach winhands' own browser (separate profile, invisible). url: open it (reuses a blank tab).
        show=True: a visible window, for the user to log in or watch; show=False: back to invisible.
        close=True: quit it. kind: brave|chrome|edge (default: WINHANDS_BROWSER or the first installed)."""
        if isinstance(url, str) and url.lower() in KINDS and (kind is None or "://" in str(kind)):
            url, kind = kind, url.lower()  # browser('brave', url) of older docs
        if kind is not None:
            kind = str(kind).lower()
            if kind not in KINDS:
                raise ValueError(f"kind must be one of {KINDS}")
        if url:
            self._guard_tab("", url)
        if close:
            return self.quit(kind)
        if show is True:
            return self._relaunch(visible=True, kind=kind, url=url)
        if show is False and self._browser(kind).endpoint() and self._browser(kind).state().get("mode") == "visible":
            return self._relaunch(visible=False, kind=kind, url=url)
        fresh = not self._browser(kind).dir.exists()
        self._conn(launch=True, kind=kind)
        pages = self._pages()
        if url:
            same = next((t for t in pages if t.get("url", "").rstrip("/") == url.rstrip("/")), None)
            blank = next((t for t in pages if _BLANK.match(t.get("url", ""))), None)
            if same:
                out = self.attach(same)
            elif blank:
                self.attach(blank)
                out = self.navigate(url)
            else:
                out = self.new_tab(url)
        else:
            if self.active and any(t["targetId"] == self.active["target_id"] for t in pages):
                out = self._tab_line()
            elif pages:
                out = self.attach(pages[0])
            else:
                out = self.new_tab("about:blank")
        if fresh:
            out += ("\n(new winhands profile: sites that need a login need it once here, done by the user: never type "
                    "their credentials; ask them, then browser(show=True))")
        return out + (self._signin_hint() if self.active and "sign-in page" not in out else "")

    def _relaunch(self, visible, kind=None, url=None):
        ob = self._browser(kind)
        want = "visible" if visible else "invisible"
        urls, focus, carry = [], url, []
        if ob.endpoint():
            if (ob.state().get("mode") or "invisible") == want:
                out = self.browser(url=url, kind=kind)
                return out if url else f"already {want}: {out}"
            self._conn(launch=False, kind=ob.kind)
            if visible and not self.confirmed:
                risk = self._work_at_risk()
                if risk:
                    raise GuardBlocked(
                        "browser(show=True) restarts winhands' browser with a window: its tabs reload and lose unsaved "
                        f"edits ({', '.join(_clip(t.get('title') or t['url'], 40) for t in risk[:4])}). Save first; "
                        "then ask the user and run(..., confirm=True)")
            for t in self._pages(launch=False):
                u = t.get("url", "")
                if SIGNIN.match(u):  # a sign-in redirect goes stale: reopen what it was signing in to
                    u = self.goals.get(t["targetId"], u)
                    focus = focus or u
                if not _BLANK.match(u) and u not in urls:
                    urls.append(u)
            carry = self._session_cookies()
            self._drop()
            ob.quit()
        if url and url not in urls:
            urls.insert(0, url)
        focus = focus or (urls[0] if urls else None)
        ob.launch(headless=not visible, spawn=self.spawn)  # the tabs open over CDP (see OwnBrowser.launch)
        cli = self._conn(launch=False, kind=ob.kind)
        if carry:  # before any tab loads: the sign-in holds
            try:
                cli.call("Storage.setCookies", {"cookies": carry}, timeout=10)
            except (CDPError, TimeoutError):
                pass
        carry = None
        start = [t["targetId"] for t in self._pages(launch=False)]
        made = {}
        for u in sorted(urls, key=lambda u: u == focus):  # the focus tab last: the one a visible window shows
            prm = {"url": u} if visible else {"url": u, "newWindow": True}
            try:
                made[u] = cli.call("Target.createTarget", prm, timeout=10)["targetId"]
            except (CDPError, TimeoutError):
                pass
        if made:
            for tid in start:  # the start tab (about:blank)
                try:
                    cli.call("Target.closeTarget", {"targetId": tid}, timeout=5)
                except (CDPError, TimeoutError):
                    pass
        self.goals = {tid: u for u, tid in made.items() if not trivial_url(u)}
        pages = self._pages(launch=False)
        tid = made.get(focus) or next(iter(made.values()), None)
        first = next((t for t in pages if t["targetId"] == tid), pages[0] if pages else None)
        out = self.attach(first) if first else self.new_tab(url or "about:blank")
        if first and made:
            self._settle_load(15)
            out = self._tab_line() + self._signin_hint()
        if visible:
            return (out + "\nA window of winhands' own browser opened (its own profile, not the user's Brave/Chrome; "
                    "it may sit behind the user's window: taskbar). Tell the user to log in there (or look) and to say "
                    "when done; then browser(show=False) makes it invisible again, logins kept.")
        return out + "\ninvisible again: the user's screen is theirs."

    def _session_cookies(self):
        """Cookies that live only as long as the browser process (a sign-in without "stay signed in"), as
        Storage.setCookies takes them: carried across winhands' own relaunches in memory, written nowhere."""
        try:
            got = self.cli.call("Storage.getCookies", timeout=10).get("cookies", [])
        except (CDPError, TimeoutError, ConnectionError):
            return []
        keep = ("name", "value", "path", "secure", "httpOnly", "sameSite", "priority", "sourceScheme", "sourcePort",
                "partitionKey")
        out = []
        for c in got:
            if not c.get("session") or c.get("partitionKeyOpaque") or not c.get("domain"):
                continue
            p = {k: c[k] for k in keep if k in c}
            if c["domain"].startswith("."):
                p["domain"] = c["domain"]
            else:  # host-only: set through its URL so it stays host-only
                p["url"] = f'{"https" if c.get("secure") else "http"}://{c["domain"]}{c.get("path") or "/"}'
            out.append(p)
        return out

    def _settle_load(self, timeout):
        """Wait (up to timeout s) for the attached tab's document to finish loading."""
        end = time.monotonic() + timeout
        while time.monotonic() < end and self.active and not self.dlg:
            try:
                r = self.cli.call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True},
                                  session_id=self.active["session_id"], timeout=3)
                if r.get("result", {}).get("value") == "complete":
                    break
            except (CDPError, TimeoutError, Interrupted):
                pass
            self.cli.pump(0.2)
        self._refresh_meta()

    def quit(self, kind=None):
        """Close winhands' browser (its logins stay in its profile)."""
        ob = self._browser(kind)
        if not ob.endpoint():
            return f"winhands' {ob.kind} was not running"
        self._conn(launch=False, kind=ob.kind)
        if not self.confirmed:
            risk = self._work_at_risk()
            if risk:
                raise GuardBlocked(
                    "closing winhands' browser loses unsaved edits in "
                    f"{', '.join(_clip(t.get('title') or t['url'], 40) for t in risk[:4])}: save first; then ask the "
                    "user and run(..., confirm=True)")
        self._drop()
        ob.quit()
        return f"closed winhands' {ob.kind}"

    def new_tab(self, url="about:blank"):
        """Open a tab in winhands' browser and attach to it (the user's browsers are never touched)."""
        self.acted = True
        self._guard_tab("", url)
        cli = self._conn()
        prm = {"url": "about:blank"}
        if not self.visible():
            prm["newWindow"] = True  # its own invisible window: always a shown, unthrottled tab
        tid = cli.call("Target.createTarget", prm)["targetId"]
        out = self.attach({"targetId": tid, "title": "", "url": "about:blank"})
        if url and url != "about:blank":
            out = self.navigate(url)
        return out

    def close_tab(self, target=None):
        """Close the attached tab (its page may ask first: unsaved changes), or the one matching target."""
        self.acted = True
        if target is not None:
            hit = self._find_tab(self._pages(launch=False), target)
            if not hit:
                raise LookupError(f"no tab matching {target!r}")
            if not (self.active and self.active["target_id"] == hit["targetId"]):
                self.cli.call("Target.closeTarget", {"targetId": hit["targetId"]})
                self._prune_tab(hit["targetId"])
                return f"closed tab {hit['targetId'][:8]}"
        cli, sid = self._act()
        tid = self.active["target_id"]
        self._closing = sid
        try:
            try:
                cli.call("Page.close", session_id=sid, timeout=5, until=lambda: self.dlg is not None)
            except (Interrupted, CDPError, TimeoutError):
                pass
            end = time.monotonic() + 3
            while self.active and not self.dlg and time.monotonic() < end:
                cli.pump(0.1)
        finally:
            self._closing = None
        if self.dlg:
            return self._dialog_line()
        if self.active:  # the page neither closed nor asked: close it for good
            self.detach_active()
            try:
                cli.call("Target.closeTarget", {"targetId": tid})
            except CDPError:
                pass
        self._prune_tab(tid)
        return f"closed tab {tid[:8]}"

    def navigate(self, url, timeout=30.0):
        """Load url in the attached tab and wait for its load event (SPAs keep loading: wait_for() what you need)."""
        self.acted = True
        self._guard_tab("", url)
        cli, sid = self._act()
        if not trivial_url(url):
            self.goals[self.active["target_id"]] = url
        self.loaded = False
        try:
            r = cli.call("Page.navigate", {"url": url}, session_id=sid, timeout=timeout,
                         until=lambda: self.dlg is not None)
        except Interrupted:
            return f"{self._tab_line()}\n{self._dialog_line()}"
        if r.get("errorText"):
            raise RuntimeError(f"navigation to {url} failed: {r['errorText']}")
        if r.get("loaderId"):
            self._wait_load(timeout)
        else:
            self._refresh_meta()
        if self.dlg:
            return f"{self._tab_line()}\n{self._dialog_line()}"
        return self._tab_line() + self._signin_hint()

    def reload(self, timeout=30.0):
        """Reload the attached tab (a page with unsaved edits may ask first: dialog())."""
        self.acted = True
        cli, sid = self._act()
        self.loaded = False
        try:
            cli.call("Page.reload", {}, session_id=sid, timeout=timeout, until=lambda: self.dlg is not None)
        except Interrupted:
            return f"{self._tab_line()}\n{self._dialog_line()}"
        self._wait_load(timeout)
        return self._tab_line()

    def back(self):
        """History back in the attached tab."""
        return self._history(-1)

    def forward(self):
        return self._history(1)

    def _history(self, step):
        self.acted = True
        cli, sid = self._act()
        h = cli.call("Page.getNavigationHistory", session_id=sid)
        i = h["currentIndex"] + step
        if not 0 <= i < len(h["entries"]):
            return f"no {'previous' if step < 0 else 'next'} page"
        self.loaded = False
        try:
            cli.call("Page.navigateToHistoryEntry", {"entryId": h["entries"][i]["id"]}, session_id=sid, timeout=15,
                     until=self._dialog_up)
        except Interrupted:
            return f"{self._tab_line()}\n{self._dialog_line()}"
        self._wait_load(15)
        if self.dlg:
            return f"{self._tab_line()}\n{self._dialog_line()}"
        return self._tab_line()

    def _signin_hint(self):
        a = self.active
        if not a or not SIGNIN.match(a.get("url", "")):
            return ""
        if self.visible():
            return ("\n(sign-in page in the VISIBLE window: the user logs in; when they say done, "
                    "browser(show=False))")
        return ("\n(sign-in page: never type the user's credentials. Ask the user to log in once: browser(show=True) "
                "opens this page in a visible window; when they finish, browser(show=False))")

    # --- snapshot ---

    def _owner(self, sid, frame_id):
        try:
            return self.cli.call("DOM.getFrameOwner", {"frameId": frame_id}, session_id=sid,
                                 timeout=3).get("backendNodeId")
        except (CDPError, TimeoutError):
            return None

    def _frame_list(self, sid):
        """[frame id] of a session's same-process frames, pre-order (its own document first)."""
        try:
            ft = self.cli.call("Page.getFrameTree", session_id=sid, timeout=5)["frameTree"]
        except (CDPError, TimeoutError, KeyError):
            return [None]
        out = []

        def walk(n):
            out.append(n["frame"]["id"])
            for c in n.get("childFrames") or []:
                walk(c)
        walk(ft)
        return out

    def _session_tree(self, sid, total, depth=0):
        """Tree of one session (the tab, or a cross-origin frame): its documents, each spliced where its <iframe>
        sits. total: [nodes left for the whole snapshot]."""
        cli = self.cli
        frames = self._frame_list(sid)
        owners, orphans = {}, []
        for fid in frames[1:]:
            o = self._owner(sid, fid)
            if o is not None:
                owners[o] = ("frame", fid)
        for osid, f in list(self.frames.items()):
            if f["parent"] == sid:
                o = self._owner(sid, f["target_id"])
                if o is not None:
                    owners[o] = ("session", osid)
                else:
                    orphans.append(("session", osid))
        docs = {}
        for fid in frames:  # pre-order: the tab's own document is built first
            if total[0] <= 0:
                break
            try:
                raw = cli.call("Accessibility.getFullAXTree", {"frameId": fid} if fid else {}, session_id=sid,
                               timeout=20).get("nodes", [])
            except (CDPError, TimeoutError):
                continue
            t = build_ax_tree(raw, sid, fid or "main", min(MAX_NODES, total[0]), owners, collapse=False)
            if t:
                total[0] -= len(flatten(t))
                docs[fid] = t
        subs = {}
        for bid, (kind, key) in owners.items():
            if kind == "frame":
                subs[bid] = docs.get(key)
            elif depth < 6 and total[0] > 0:
                subs[bid] = self._session_tree(key, total, depth + 1)
        root = docs.get(frames[0])
        if root is None:
            return None
        splice_frames(root, subs)
        for kind, key in orphans:  # a frame whose <iframe> we could not find: its content still counts
            if depth < 6 and total[0] > 0:
                t = self._session_tree(key, total, depth + 1)
                if t and (t["children"] or t["name"]):
                    root["children"].append(t)
        return root

    def _snap(self):
        tree, flat = self._read_page()
        self.reg.assign(self.active["target_id"], flat)
        self.flat[self.active["target_id"]] = flat
        return tree, flat

    def _read_page(self):
        """What the tab shows now -> (tree, flat), without touching the ids of the last snapshot."""
        cli, sid = self._act()
        a = self.active
        self._refresh_meta()
        self._guard_tab(a["title"], a["url"])
        for _ in range(3):
            if self.dlg:
                raise PageDialog(self._dialog_line())
            try:
                tree = self._session_tree(sid, [MAX_TOTAL])
                break
            except Interrupted:  # the page opened a dialog meanwhile: alerts are accepted, others raise above
                self._service()
        else:
            raise PageDialog("the page keeps opening alerts: observe() again")
        if tree is None:
            tree = _doc_node(("cdp", sid, "root", "doc"), a["title"], [], sid, "")
        tree = collapse_lists(tree)
        return tree, all_nodes(tree)

    def _dialog_line(self):
        d = self.dlg or {}
        kind = d.get("type", "dialog")
        extra = (" (accepting leaves the page: its unsaved edits are lost; dialog(True) needs confirm=True)"
                 if kind == "beforeunload" else "")
        return (f'the page shows a {kind} dialog: "{_clip(d.get("message", ""), 150)}"{extra}: '
                f"dialog(True) accepts, dialog(False) dismisses")

    def _pop_notes(self):
        out, self.notes = self.notes, []
        return "\n".join(f"note: {n}" for n in out)

    def observe(self, mode="tree", cap=SHOW_LINES):
        """Snapshot of the attached tab: tree (or the diff since the last look) with ids for click/type/find."""
        self._act(allow_dialog=True)
        if not self.dlg:
            try:
                tree, flat = self._snap()
            except PageDialog:
                if not self.dlg:
                    raise
        if self.dlg:
            head = f"{self._tab_line()}\n{self._dialog_line()}"
            return {"text": "\n".join(p for p in (head, self._pop_notes()) if p), "canvas": False,
                    "target_id": self.active["target_id"]}
        a = self.active
        tid = a["target_id"]
        lines = self.reg.lines([n for n in flat if not n.get("offlist")])
        head = self._tab_line()
        if mode == "diff" and tid in self.last and self.last_url.get(tid) == a["url"]:
            body = diff(self.last[tid], lines, cap=cap)
        else:
            if mode == "diff":
                head += "\n(new page: its tree)"
            body = render(tree, self.reg)
            focused = next((self.reg.id_of(n) for n in flat if n["focused"]), None)
            if focused:
                body += f"\nfocused: {focused}"
            rows = body.splitlines()
            if len(rows) > cap:
                body = "\n".join(rows[:cap] + [f"... +{len(rows) - cap} lines: find(role=, name=) searches all "
                                                f"{len(flat)} nodes"])
        self.last[tid], self.last_url[tid] = lines, a["url"]
        text = "\n".join(p for p in (head + self._signin_hint(), body, self._pop_notes()) if p)
        useful = [n for n in flat if n["role"] in INTERACTIVE or (n["role"] == "text" and n["name"])]
        self._fresh_obs = (tid, head)
        return {"text": text, "canvas": len(useful) < 3, "target_id": tid}

    def after_action(self):
        """--- state --- after a run: what the run changed in the attached tab (short)."""
        notes = self._pop_notes()
        if not self.active:
            return "\n".join(p for p in (notes, "(no browser tab attached)") if p)
        if not self.acted:
            return "\n".join(p for p in (f"{self._tab_line()} (no browser action)", notes) if p)
        fresh = self.__dict__.get("_fresh_obs")
        if fresh and fresh[0] == self.active["target_id"] and not self.dlg:
            self._release()
            return "\n".join(p for p in (f"{fresh[1]} (already observed in run)", notes) if p)
        if SETTLE > 0:
            time.sleep(SETTLE)
        try:
            text = self.observe(mode="diff", cap=DIFF_LINES)["text"]
        except Exception as e:
            text = f"{self._tab_line()}\n(could not read the tab: {e})"
        self._release()
        return "\n".join(p for p in (text, notes) if p)

    # --- search & element resolution ---

    def _match(self, flat, role, name):
        r = role.lower().replace(" ", "") if role else None
        r = _ROLE_ALIAS.get(r, r)
        t = " ".join(str(name).split()).lower() if name else None
        # a document is named after its page title: wait_for("Power Apps") must wait for the content, not match that
        hits = [n for n in flat if (n["role"].replace(" ", "") == r if r else n["role"] != "document") and
                (not t or t in " ".join([n["name"], n["value"], *n.get("extra", [])]).lower())]
        if t:
            hits.sort(key=lambda n: (n["name"].lower() != t, n["role"] not in INTERACTIVE))
        return hits

    def find(self, role=None, name=None, raw=False, fresh=False):
        """Search the attached tab (latest snapshot first, then a fresh one). Exact names first."""
        if not self.active:
            raise LookupError("no browser tab attached: browser(url) or tab(...) first")
        tid = self.active["target_id"]
        hits = []
        if not fresh and tid in self.flat and tid in self.reg.current:
            hits = self._match(self.flat[tid], role, name)
        if not hits:
            _, flat = self._snap()
            hits = self._match(flat, role, name) or (loose_hits(self._match(flat, role, None), name) if name else [])
        ids = [self.reg.id_of(n) for n in hits]
        if raw:
            return ids
        return "\n".join(node_line(i, n) for i, n in zip(ids, hits)) or "(none)"

    def _only_loose(self, ids, name):
        return bool(ids and name and ids[0] in self.reg.rec and is_loose(self.reg.rec[ids[0]], name))

    def _instead(self, name):
        near = similar_nodes(self.flat.get(self.active["target_id"], ()) if self.active else (), name or "")
        return "; similar: " + ", ".join(f"""{self.reg.id_of(n)} {n['role']} "{_clip(n['name'])}\"""" for n in near) if near else ""

    def wait_for(self, name=None, role=None, timeout=10.0, gone=False):
        """Poll fresh snapshots until an element matching name/role shows up -> its id. gone=True: until it is missing
        from two in a row (a page that redraws is blank for a moment) -> True."""
        if name is None and role is None:
            raise ValueError("wait_for() requires name and/or role")
        end, missing, seen = time.monotonic() + timeout, 0, False
        acted, exact_until = self.__dict__.get("_acted_at"), min(end, time.monotonic() + EXACT_WAIT)
        tid = self.active["target_id"] if self.active else None
        exact, blank, was = False, 0, set()  # as in Desk._wait_gone()
        while True:
            self.stop()
            try:
                ids = self.find(role=role, name=name, raw=True, fresh=True)
            except LookupError:
                if gone and tid and not self.active:
                    return True  # it went away with its tab
                raise
            now, late = time.monotonic(), time.monotonic() >= end
            if gone:
                loose = self._only_loose(ids, name)
                exact = exact or bool(ids) and not loose
                ids = same_element([] if exact and loose else ids, name, self.reg.rec, was)
                flat = self.flat.get(tid) or ()  # a document (the page or an iframe) with nothing inside is loading
                empty = any(n["role"] == "document" and not n.get("children") for n in flat)
                blank = 0 if ids or not empty else blank or now
            seen = seen or bool(ids)
            if not (blank and now - blank < BLANK_WAIT):
                missing = 0 if ids else missing + 1
            if gone and missing > 1 and (seen or late or acted is None or time.perf_counter() - acted >= SHOW_UP):
                return True
            if ids and not gone and (not self._only_loose(ids, name) or time.monotonic() >= exact_until):
                return ids[0]
            if late and not (gone and (missing or blank)):
                raise TimeoutError(f"{name!r} (role={role!r}) " + (f"still there after {timeout}s" if gone else
                                   f"did not show up in {timeout}s{self._instead(name)}"))
            time.sleep(0.25)

    def _rec(self, i, name=None, role=None):
        if not self.active:
            raise LookupError("no browser tab attached: browser(url) or tab(...) first")
        if isinstance(i, str) and i.strip().isdigit():
            i = int(i)
        if i is None:
            if not name and not role:
                raise ValueError("say which element: an id, name= or role= (the id given was None)")
            ids = self.find(role=role, name=name, raw=True)
            t, t0 = self.__dict__.get("_acted_before"), time.perf_counter()
            if t is not None and t0 - t < ACTED_LATELY:  # as Desk._being_opened()
                while ((not ids or name and not is_exact(self.reg.rec.get(ids[0], {}), name))
                       and time.perf_counter() - t0 < (EXACT_WAIT if ids else OPEN_WAIT)):
                    self.stop()
                    time.sleep(0.15)
                    ids = self.find(role=role, name=name, raw=True, fresh=True)
            if not ids:
                if not self.__dict__.get("_reading"):
                    self.__dict__["_acted_at"] = None
                raise LookupError(f"no element name={name!r} role={role!r} in the tab (observe() to look)"
                                  + self._instead(name))
            i = ids[0]
        tid = self.active["target_id"]
        rec = self.reg.rec.get(i)
        if rec is None or i not in self.reg.current.get(tid, ()):
            raise StaleTarget(f"id {i} is not in the latest snapshot of this tab; observe again")
        return {**rec, "id": i}

    def _desc(self, rec):
        return f'{rec.get("id", "")} {rec["role"]} "{_clip(rec["name"])}"'.strip()

    def _sid(self, rec):
        return rec.get("session_id") or self.active["session_id"]

    def _verify(self, rec):
        """Fail closed unless the element still is what the snapshot said (same DOM node, role and name): pages
        reuse DOM nodes for other content when they re-render."""
        bid = rec.get("backend_id")
        if bid is None:
            raise StaleTarget(f"{self._desc(rec)} has no DOM node; observe again")
        try:
            nodes = self.cli.call("Accessibility.getPartialAXTree", {"backendNodeId": bid, "fetchRelatives": False},
                                  session_id=self._sid(rec), timeout=5).get("nodes", [])
        except CDPError:
            raise StaleTarget(f"{self._desc(rec)} is gone (the page re-rendered); observe again") from None
        n = next((x for x in nodes if x.get("backendDOMNodeId") == bid), None)
        if n is None or n.get("ignored"):
            raise StaleTarget(f"{self._desc(rec)} is gone or hidden now; observe again")
        role, name = ax_role_name(n)
        same_role = role == rec["role"] or (rec["role"] == "pane" and role == "document")
        same_name = name == rec["name"] or (rec["role"] == "text" and rec["name"].startswith(name))
        if not (same_role and same_name):
            raise StaleTarget(f'{self._desc(rec)} changed: it is now {role} "{_clip(name)}"; observe again')

    # --- geometry (every click goes where a hit test proved it lands on the element) ---

    def _obj(self, sid, bid):
        self._groups.add(sid)
        try:
            return self.cli.call("DOM.resolveNode", {"backendNodeId": bid, "objectGroup": "winhands"},
                                 session_id=sid, timeout=3)["object"]["objectId"]
        except (CDPError, KeyError):
            raise StaleTarget("its DOM node is gone (the page re-rendered); observe again") from None

    def _on(self, sid, bid, fn, *args):
        """Run JS function fn with this = the node -> its value."""
        oid = self._obj(sid, bid)
        r = self.cli.call("Runtime.callFunctionOn", {
            "objectId": oid, "functionDeclaration": fn, "returnByValue": True,
            "arguments": [a if isinstance(a, dict) else {"value": a} for a in args]}, session_id=sid, timeout=5)
        if "exceptionDetails" in r:
            raise RuntimeError(f"js on element: {r['exceptionDetails'].get('text')}")
        return r.get("result", {}).get("value")

    def _release(self):
        if self.cli and not self.cli.closed:
            for sid in self._groups:
                try:
                    self.cli.call("Runtime.releaseObjectGroup", {"objectGroup": "winhands"}, session_id=sid,
                                  timeout=2)
                except Exception:
                    pass
        self._groups.clear()

    def _metrics(self, sid):
        """(scroll x, scroll y, width, height) of a session's viewport, CSS px."""
        try:
            v = self.cli.call("Page.getLayoutMetrics", session_id=sid, timeout=3)["cssLayoutViewport"]
            return v.get("pageX", 0), v.get("pageY", 0), v["clientWidth"], v["clientHeight"]
        except (CDPError, KeyError):
            return 0, 0, VIEWPORT[0], VIEWPORT[1]

    def _origin(self, sid):
        """Where session sid's viewport sits in the tab's viewport -> (x, y, [(parent session, its <iframe> backend id,
        parent origin)] from the tab down)."""
        if sid == self.active["session_id"]:
            return 0.0, 0.0, []
        f = self.frames.get(sid)
        owner = self._owner(f["parent"], f["target_id"]) if f else None
        if owner is None:
            raise StaleTarget("its frame is gone; observe again")
        try:
            c = self.cli.call("DOM.getBoxModel", {"backendNodeId": owner}, session_id=f["parent"],
                              timeout=3)["model"]["content"]
        except CDPError:
            raise StaleTarget("its frame is not rendered; observe again") from None
        px, py, chain = self._origin(f["parent"])
        return px + min(c[0::2]), py + min(c[1::2]), chain + [(f["parent"], owner, (px, py))]

    def _quads(self, sid, bid):
        try:
            qs = self.cli.call("DOM.getContentQuads", {"backendNodeId": bid}, session_id=sid, timeout=3).get("quads", [])
        except CDPError as e:
            if "No node" in e.message or "not found" in e.message.lower():
                raise StaleTarget("its DOM node is gone (the page re-rendered); observe again") from None
            qs = []
        boxes = [_quad_box(q) for q in qs if len(q) == 8]
        return sorted((b for b in boxes if b[2] - b[0] >= 1 and b[3] - b[1] >= 1),
                      key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))

    def _hit(self, sid, x, y, metrics):
        """Backend id of the node a click at viewport point (x, y) of session sid lands on (hit testing takes
        document coordinates: viewport + scroll)."""
        sx, sy, _, _ = metrics
        try:
            return self.cli.call("DOM.getNodeForLocation", {"x": round(x + sx), "y": round(y + sy),
                                                            "includeUserAgentShadowDOM": False},
                                 session_id=sid, timeout=3).get("backendNodeId")
        except CDPError:
            return None

    def _reaches(self, sid, bid, hb):
        if hb is None:
            return False
        if hb == bid:
            return True
        try:
            return bool(self._on(sid, bid, _JS_REACHES, {"objectId": self._obj(sid, hb)}))
        except (StaleTarget, RuntimeError, CDPError):
            return False

    def _box_model(self, sid, bid):
        try:
            return self.cli.call("DOM.getBoxModel", {"backendNodeId": bid}, session_id=sid, timeout=3)["model"]
        except (CDPError, KeyError):
            raise StaleTarget("its frame is not rendered; observe again") from None

    def _reveal(self, sid, bid):
        """Scroll the element into view in its own document, then its <iframe> in each parent document: each of
        those scrolls is synchronous in its renderer (Chromium's own propagation to parent frames is not)."""
        try:
            self.cli.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid}, session_id=sid, timeout=3)
        except CDPError as e:
            if "No node" in e.message or "not found" in e.message.lower():
                raise StaleTarget("its DOM node is gone (the page re-rendered); observe again") from None
        boxes = self._quads(sid, bid)
        if not boxes:
            return
        x0, y0, x1, y1 = boxes[0]
        cur = sid
        while cur != self.active["session_id"]:
            f = self.frames.get(cur)
            owner = self._owner(f["parent"], f["target_id"]) if f else None
            if owner is None:
                raise StaleTarget("its frame is gone; observe again")
            p = f["parent"]
            m = self._box_model(p, owner)
            cx, cy = min(m["content"][0::2]), min(m["content"][1::2])
            bx, by = min(m["border"][0::2]), min(m["border"][1::2])
            try:  # rect: relative to the <iframe>'s border box
                self.cli.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": owner, "rect": {
                    "x": cx - bx + x0, "y": cy - by + y0, "width": max(1.0, x1 - x0), "height": max(1.0, y1 - y0)}},
                    session_id=p, timeout=3)
            except CDPError:
                pass
            m = self._box_model(p, owner)
            cx, cy = min(m["content"][0::2]), min(m["content"][1::2])
            x0, y0, x1, y1 = cx + x0, cy + y0, cx + x1, cy + y1
            cur = p

    def _await_paint(self, sid):
        """Let the documents that hold sid's frame paint twice. The browser sends a mouse event into a cross-origin
        frame (or not) by where the last painted frame drew it, not by the DOM: after a scroll or a layout change
        that lags a frame or two."""
        chain, s = [], sid
        while s in self.frames:
            s = self.frames[s]["parent"]
            chain.append(s)
        for s in chain or [self.active["session_id"]]:
            try:
                self.cli.call("Runtime.evaluate", {"expression": _JS_PAINT, "awaitPromise": True,
                                                   "returnByValue": True}, session_id=s, timeout=2)
            except (CDPError, TimeoutError):
                pass

    def _geometry(self, sid, bid):
        boxes = self._quads(sid, bid)
        ox, oy, chain = self._origin(sid)
        return boxes, ox, oy, chain

    def _probe(self, rec, sid, bid, geo):
        """Hit-test spread points of the element -> the first tab-viewport point where a click reaches it, in its
        own frame and, for a cross-origin frame, at its <iframe> in every parent document (else Covered)."""
        boxes, ox, oy, chain = geo
        if not boxes:
            raise StaleTarget(f"{self._desc(rec)} is not rendered (hidden or zero size); observe again")
        mets = {s: self._metrics(s) for s in {sid, *(c[0] for c in chain)}}
        _, _, vw, vh = mets[sid]
        blocker, tried = None, 0
        for box in boxes[:3]:
            for x, y in probe_points(box):
                if not (0 <= x < vw and 0 <= y < vh):
                    continue
                tried += 1
                hb = self._hit(sid, x, y, mets[sid])
                if not self._reaches(sid, bid, hb):
                    blocker = blocker if blocker is not None else (sid, hb)
                    continue
                X, Y = ox + x, oy + y
                bad = None
                for psid, owner, (px, py) in chain:  # the <iframe> must be what is on top there, at every level
                    lx, ly = X - px, Y - py
                    _, _, pw, ph = mets[psid]
                    if not (0 <= lx < pw and 0 <= ly < ph):
                        bad = (psid, None)
                        break
                    phb = self._hit(psid, lx, ly, mets[psid])
                    if phb != owner:
                        bad = (psid, phb)
                        break
                if bad:
                    blocker = blocker if blocker is not None else bad
                    continue
                return X, Y
        if not tried:
            raise Covered(f"{self._desc(rec)} is outside the visible area (scrolled away inside a clipped box): "
                          "scroll its container, or click(id, force=True) clicks it through JavaScript")
        raise Covered(f"{self._desc(rec)} is covered by {self._blocker(blocker)}: close or move it first "
                      "(observe() / key('esc')), or click(id, force=True) clicks it through JavaScript")

    def _point(self, rec):
        """Tab-viewport point where a click lands on rec: scrolled into view, hit-tested, and measured again right
        after, until it holds still (an animation). With cross-origin frames in the tab, measured only once the
        documents painted (the browser routes the click by the painted frame)."""
        sid, bid = self._sid(rec), rec.get("backend_id")
        if bid is None:
            raise StaleTarget(f"{self._desc(rec)} has no DOM node; observe again")
        self._reveal(sid, bid)
        settle = sid in self.frames
        for _ in range(4):
            if settle:
                self._await_paint(sid)
            geo = self._geometry(sid, bid)
            X, Y = self._probe(rec, sid, bid, geo)
            now = self._geometry(sid, bid)
            if now[0][:1] == geo[0][:1] and now[1:3] == geo[1:3]:
                return X, Y
            settle = True  # it moved meanwhile: let it paint, measure again
        raise Covered(f"{self._desc(rec)} keeps moving (an animation, or the page scrolls): wait_for()/observe(), "
                      "then retry")

    def _blocker(self, blocker):
        if not blocker or blocker[1] is None:
            return "something (or it is scrolled out of its frame)"
        sid, hb = blocker
        known = next((n for n in self.flat.get(self.active["target_id"], ())
                      if n.get("backend_id") == hb and (n.get("session_id") or self.active["session_id"]) == sid), None)
        if known:
            return f'{self.reg.id_of(known)} {known["role"]} "{_clip(known["name"])}"'
        try:
            return self._on(sid, hb, _JS_DESCRIBE) or "something"
        except Exception:
            return "something"

    # --- input ---

    # A page dialog (alert/confirm/prompt) stops the page until it is answered. Input calls are renderer-bound, so
    # the client's guard (_dialog_up) raises Interrupted: sent=True when the page opened the dialog in answer to
    # what the action meant to do (the click, the key, the text), sent=False when the action did not get that far.

    def _answered(self):
        """The page answered the action with a dialog: an alert is accepted (and noted), any other one stays up for
        dialog() -> the line to show (None after an alert)."""
        self._service()
        return self._dialog_line() if self.dlg else None

    def _mouse(self, kind, x, y, button="none", count=0, buttons=0, dx=0, dy=0):
        p = {"type": kind, "x": float(x), "y": float(y), "button": button, "buttons": buttons}
        if count:
            p["clickCount"] = count
        if kind == "mouseWheel":
            p["deltaX"], p["deltaY"] = float(dx), float(dy)
        self.cli.call("Input.dispatchMouseEvent", p, session_id=self.active["session_id"], timeout=5)

    def _press(self, x, y, button="left", count=1):
        """Move there, then press and release count times (Interrupted.sent: a press or release reached the page)."""
        mask = {"left": 1, "right": 2, "middle": 4}.get(button, 1)
        try:
            self._mouse("mouseMoved", x, y)
        except Interrupted as e:
            raise Interrupted(e.method, sent=False) from None
        for i in range(1, count + 1):
            self._mouse("mousePressed", x, y, button, i, mask)
            self._mouse("mouseReleased", x, y, button, i, 0)

    @_acting
    def click_at(self, x, y, btn="left", count=1):
        """Click at a point of the tab's viewport (CSS px, as in its shots)."""
        self.stop()
        self.acted = True
        self._act()
        try:
            self._press(x, y, btn, count)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    @_acting
    def move(self, x, y):
        self.acted = True
        self._act()
        try:
            self._mouse("mouseMoved", x, y)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    @_acting
    def hover(self, id=None, name=None, role=None):
        """Move the tab's pointer onto an element (menus/tooltips that open on hover)."""
        self.stop()
        self.acted = True
        self._act()
        rec = self._rec(id, name, role)
        self._verify(rec)
        x, y = self._point(rec)
        try:
            self._mouse("mouseMoved", x, y)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    @_acting
    def drag(self, path, btn="left", duration=0.3):
        """Press at path[0], move through the points, release at the end (HTML5 drag and drop included)."""
        self.stop()
        self.acted = True
        cli, sid = self._act()
        mask = {"left": 1, "right": 2, "middle": 4}.get(btn, 1)
        pts = [tuple(map(float, p)) for p in path]
        if len(pts) < 2:
            raise ValueError("drag needs at least two points")
        steps = []
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            n = max(1, int(max(abs(bx - ax), abs(by - ay)) / 12))
            steps += [(ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(1, n + 1)]
        dt = min(0.03, duration / max(1, len(steps)))
        dropped = []
        prev, stop = cli.on_event, getattr(cli, "stop", None)
        stage = "start"  # -> "pressed" -> "end" (the drop / the release: what the drag meant to do)

        def watch(ev):
            if ev.get("method") == "Input.dragIntercepted":
                dropped.append(ev["params"]["data"])
            if prev:
                prev(ev)
        cli.on_event = watch
        try:
            try:
                cli.call("Input.setInterceptDrags", {"enabled": True}, session_id=sid, timeout=3)
            except CDPError:
                pass
            self._mouse("mouseMoved", *pts[0])
            stage = "pressed"  # said first: a stop can come while the press waits for its answer
            self._mouse("mousePressed", *pts[0], btn, 1, mask)
            for x, y in steps:
                self.stop()
                if dropped:
                    break
                self._mouse("mouseMoved", x, y, btn, 0, mask)
                time.sleep(dt)
            if dropped:  # an HTML5 drag started: deliver it as drag events at the end point
                ex, ey = pts[-1]
                for kind in ("dragEnter", "dragOver", "drop"):
                    stage = "end" if kind == "drop" else stage
                    cli.call("Input.dispatchDragEvent", {"type": kind, "x": ex, "y": ey, "data": dropped[0]},
                             session_id=sid, timeout=5)
            stage = "end"
            self._mouse("mouseReleased", *pts[-1], btn, 1, 0)
            stage = "released"
        except Interrupted as e:
            if not (e.sent and stage == "end"):
                raise
            return self._answered()
        finally:
            def end(method, **params):
                try:
                    cli.call(method, params, session_id=sid, timeout=5)
                except Exception:
                    pass

            def let_go():
                if stage == "pressed" and not self.dlg:  # never leave the button held down (kill switch, errors)
                    # outside the page: neither the drop nor, as at the start point, a click on what was held
                    out = {"x": -10, "y": -10}
                    end("Input.dispatchMouseEvent", type="mouseMoved", button=btn, buttons=mask, **out)
                    try:
                        cli.pump(0.15)  # the news that an HTML5 drag started can come after the answer to the move
                    except Exception:
                        pass
                    if dropped:  # an HTML5 drag goes on, and takes every later click, until it is dropped or cancelled
                        end("Input.dispatchDragEvent", type="dragCancel", data=dropped[0], **out)
                    end("Input.dispatchMouseEvent", type="mouseReleased", button=btn, buttons=0, clickCount=1, **out)
                end("Input.setInterceptDrags", enabled=False)
            try:
                cli.stop = lambda: None  # what stopped the drag would stop this too
                try:
                    let_go()
                except BaseException:  # a stop also arrives by itself, at any point (server._interrupt): do it all again
                    let_go()
                    raise
            finally:
                cli.on_event, cli.stop = prev, stop

    @_acting
    def wheel(self, clicks, x=None, y=None):
        """Mouse wheel at a point (default: the viewport centre); negative clicks = down, as on the desktop."""
        self.acted = True
        cli, sid = self._act()
        _, _, vw, vh = self._metrics(sid)
        try:
            self._mouse("mouseWheel", vw / 2 if x is None else x, vh / 2 if y is None else y, dy=-clicks * 100)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()
        time.sleep(0.04)

    @_acting
    def scroll(self, id=None, dir="down", n=3, name=None, role=None):
        """Wheel n notches over an element (default: the page) in dir up/down/left/right."""
        self.acted = True
        cli, sid = self._act()
        _, _, vw, vh = self._metrics(sid)
        x, y = vw / 2, vh / 2
        if id is not None or name is not None or role is not None:
            rec = self._rec(id, name, role)
            self._verify(rec)
            x, y = self._point(rec)
        d = n * 100
        dx, dy = {"down": (0, d), "up": (0, -d), "right": (d, 0), "left": (-d, 0)}.get(dir, (0, d))
        try:
            self._mouse("mouseWheel", x, y, dx=dx, dy=dy)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()
        time.sleep(0.04)

    @_acting
    def click(self, id=None, name=None, role=None, button="left", double=False, force=False):
        """Click an element where a hit test proved the click lands on it (else Covered: nothing clicked).
        force=True clicks a covered one through JavaScript. <select>/<option>: picks the option."""
        self.stop()
        self.acted = True
        self._act()
        rec = self._rec(id, name, role)
        if risky(rec["name"]) and rec.get("role") not in NON_RISKY_CLICK_ROLES and not self.confirmed:
            raise GuardBlocked(f"clicking {rec['name']!r} is risky: ask the user, then run(..., confirm=True)")
        self._verify(rec)
        sid, bid = self._sid(rec), rec["backend_id"]
        if rec["role"] in ("list item", "combo box") and button == "left":
            tag = self._on(sid, bid, _JS_TAG) or ""
            if tag == "option":
                try:
                    r = self._on(sid, bid, _JS_SELECT, rec["name"])
                except Interrupted as e:
                    if not e.sent:
                        raise
                    return self._answered()
                if r != "ok":
                    raise LookupError(r)
                return
            if tag.startswith("select"):
                raise ValueError(f"{self._desc(rec)} is a native dropdown: set_value(id, 'Option text') picks one")
        try:
            x, y = self._point(rec)
        except Covered:
            if not force or button != "left":
                raise
            try:
                self._on(sid, bid, _JS_CLICK)
            except Interrupted as e:
                if not e.sent:
                    raise
                return self._answered()
            return
        try:
            self._press(x, y, button, 2 if double else 1)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    def dclick(self, id=None, **kw):
        return self.click(id, double=True, **kw)

    def rclick(self, id=None, **kw):
        return self.click(id, button="right", **kw)

    def _focus(self, rec):
        """Put the page's keyboard focus on rec (click it, else DOM.focus) and check it took. Raises instead of
        typing somewhere else."""
        sid, bid = self._sid(rec), rec.get("backend_id")
        state = self._on(sid, bid, _JS_FOCUS) or 0
        if not state & 1:
            try:
                self._press(*self._point(rec))
                state = self._on(sid, bid, _JS_FOCUS) or 0
            except Covered:
                pass
        if not state & 1:
            try:
                self.cli.call("DOM.focus", {"backendNodeId": bid}, session_id=sid, timeout=3)
            except CDPError:
                pass
            state = self._on(sid, bid, _JS_FOCUS) or 0
        if not state & 1:
            raise RuntimeError(f"could not put the keyboard focus on {self._desc(rec)} (covered or not focusable): "
                               "observe() and pick the text field itself")
        if not state & 2:
            raise ValueError(f"{self._desc(rec)} is not a text field (the focus is on a non-editable element)")
        return sid

    def _keys(self, spec, times=1):
        """Interrupted.sent: the main key of the last repetition reached the page (the chord did what it does)."""
        cli, sid = self.cli, self.active["session_id"]
        evs, main = key_events(spec), len(_split_spec(spec)[0])
        times = max(1, times)
        for r in range(times):
            for i, ev in enumerate(evs):
                try:
                    cli.call("Input.dispatchKeyEvent", ev, session_id=sid, timeout=5)
                except Interrupted as e:
                    raise Interrupted(e.method, e.sent and r == times - 1 and i >= main) from None

    @_acting
    def key(self, spec, times=1):
        """Key or chord into the tab's focused element: key('ctrl+s'), key('enter', times=2). Page shortcuts only:
        the browser's own (ctrl+t/w/l, f5) do nothing here: new_tab(), close_tab(), navigate(), reload()."""
        self.stop()
        self.acted = True
        if presses_enter(spec):
            self._chat_guard()
        self._act()
        try:
            self._keys(spec, times)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    def _clip_write(self, text, sid=None):
        """Put text on the invisible browser's own clipboard (never the user's) -> True if it worked."""
        if self.visible():
            return False
        r = self.cli.call("Runtime.evaluate", {
            "expression": f"navigator.clipboard.writeText({json.dumps(text)}).then(()=>1)",
            "awaitPromise": True, "returnByValue": True, "userGesture": True},
            session_id=sid or self.active["session_id"], timeout=10)
        return "exceptionDetails" not in r and r.get("result", {}).get("value") == 1

    def _insert(self, text, sid=None, keys=False):
        """Text at the caret of the focused element, exactly as given. Multi-line text is pasted from the invisible
        browser's own clipboard: code editors (Monaco: the Power Apps formula bar) re-indent typed newlines."""
        if keys:  # Interrupted.sent: the last character reached the page
            chars = [ch for ch in text if ch != "\r"]
            for k, ch in enumerate(chars):
                self.stop()
                try:
                    if ch == "\n":
                        self._keys("enter")
                    else:
                        for ev in char_events(ch):
                            self.cli.call("Input.dispatchKeyEvent", ev, session_id=self.active["session_id"],
                                          timeout=5)
                except Interrupted as e:
                    raise Interrupted(e.method, e.sent and k == len(chars) - 1) from None
            return
        if "\n" in text or "\t" in text:
            try:
                pasted = self._clip_write(text, sid)
            except Interrupted as e:
                raise Interrupted(e.method, sent=False) from None
            if pasted:
                self._keys("ctrl+v")
                return
        self.cli.call("Input.insertText", {"text": text}, session_id=self.active["session_id"], timeout=15)

    def _check_caret(self):
        """type() with no target: some text field must have the keyboard focus (else the text goes nowhere)."""
        r = self.cli.call("Runtime.evaluate", {"expression": _JS_ACTIVE, "returnByValue": True},
                          session_id=self.active["session_id"], timeout=5).get("result", {}).get("value")
        if r not in ("edit", "frame"):
            raise LookupError(f"no text field has the keyboard focus (focus: {r or 'none'}): "
                              "type(text, id=...) / click the field first")

    @_acting
    def type(self, text, id=None, name=None, role=None, enter=False, keys=False):
        """With a target: focus that field and REPLACE its text (like set_value), then Enter if enter=True.
        Without: insert at the current caret. keys=True types key by key (fields that need key events)."""
        self.stop()
        self.acted = True
        text = str(text)
        field = (id, name, role) if (id, name, role) != (None, None, None) else None
        if enter or keys and "\n" in text:  # typed key by key, a line break is an Enter
            self._chat_guard(field)
        self._act()
        sid = None
        if id is not None or name is not None or role is not None:
            rec = self._rec(id, name, role)
            self._verify(rec)
            sid = self._focus(rec)
            self._keys("ctrl+a")
            if not text:
                try:
                    self._keys("delete")
                except Interrupted as e:
                    if not e.sent or enter:
                        raise
                    return self._answered()
        elif text and not keys:
            self._check_caret()
        if text:
            try:
                self._insert(text, sid, keys)
            except Interrupted as e:
                if not e.sent or enter:  # the text did not all get there, or Enter was never pressed
                    raise
                return self._answered()
        if enter:
            time.sleep(0.05)
            try:
                self._chat_guard(field)  # the page can show its Send button only now that there is a text
            except GuardBlocked as e:
                raise GuardBlocked(f"{e}. The text is already in the field: only key('enter') is missing") from None
            try:
                self._keys("enter")
            except Interrupted as e:
                if not e.sent:
                    raise
                return self._answered()

    @_acting
    def set_value(self, id=None, value="", name=None, role=None):
        """Replace a field's text exactly (inputs, text areas, rich editors like Monaco) or pick a <select> option."""
        self.stop()
        self.acted = True
        self._act()
        rec = self._rec(id, name, role)
        self._verify(rec)
        sid = self._sid(rec)
        try:
            if (self._on(sid, rec["backend_id"], _JS_TAG) or "").startswith("select"):
                try:
                    r = self._on(sid, rec["backend_id"], _JS_SELECT, str(value))
                except Interrupted as e:
                    raise Interrupted(e.method, e.sent) from None
                if r != "ok":
                    raise LookupError(r)
                return
            self._focus(rec)
            self._keys("ctrl+a")
        except Interrupted as e:
            if not (e.sent and e.method == "Runtime.callFunctionOn"):  # only the <select> change itself counts
                raise Interrupted(e.method, sent=False) from None
            return self._answered()
        try:
            if value == "" or value is None:
                self._keys("delete")
            else:
                self._insert(str(value), sid)
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    @_acting
    def copy(self, id=None, name=None, role=None):
        """Read text from an element (by id/name/role) or the current selection / active text field."""
        self.stop()
        cli, sid = self._act()
        if id is not None or name is not None or role is not None:
            self.__dict__.update(_reading=True, _acted_before=self.__dict__.get("_acted_at"))  # reading is no action
            rec = self._rec(id, name, role)
            self._verify(rec)
            esid, bid = self._sid(rec), rec["backend_id"]
            txt = self._on(esid, bid, _JS_COPY_EL)
            txt = "" if txt is None else str(txt)
            if not txt and rec.get("role") == "edit" and rec.get("value") and not self.visible():
                try:
                    self._focus(rec)
                    self._keys("ctrl+a")
                    self._keys("ctrl+c")
                    r = cli.call("Runtime.evaluate", {
                        "expression": "navigator.clipboard.readText()",
                        "awaitPromise": True, "returnByValue": True, "userGesture": True},
                        session_id=esid, timeout=5)
                    val = r.get("result", {}).get("value")
                    if "exceptionDetails" not in r and isinstance(val, str) and val:
                        return val
                except (CDPError, TimeoutError, RuntimeError, ValueError):
                    pass
                return str(rec.get("value") or "")
            return txt
        r = cli.call("Runtime.evaluate", {"expression": _JS_COPY_ACTIVE, "returnByValue": True},
                     session_id=sid, timeout=5)
        val = r.get("result", {}).get("value")
        return "" if val is None else str(val)

    @_acting
    def paste(self, text, id=None, name=None, role=None, replace=False):
        """Paste text with Ctrl+V from the invisible browser's OWN clipboard (never the user's) into the focused
        element or the given one: big formulas, YAML of Power Apps controls onto the canvas. replace=True: instead of
        what the field holds."""
        self.stop()
        self.acted = True
        if self.visible():
            raise RuntimeError("paste() needs the invisible browser: a visible one shares the user's clipboard "
                               "(browser(show=False) first, or type())")
        cli, sid = self._act()
        if id is not None or name is not None or role is not None:
            rec = self._rec(id, name, role)
            self._verify(rec)
            sid = self._sid(rec)
            try:
                self._press(*self._point(rec))
            except Covered:
                cli.call("DOM.focus", {"backendNodeId": rec["backend_id"]}, session_id=sid, timeout=3)
        text = str(text)
        if replace and not text:
            try:
                self._keys("ctrl+a")
                self._keys("delete")
            except Interrupted as e:
                if not e.sent:
                    raise
                return self._answered()
            return
        if not self._clip_write(text, sid):
            raise RuntimeError("could not write the browser's clipboard (page blocks it): use type()")
        if replace:
            try:
                self._keys("ctrl+a")
            except Interrupted as e:
                raise Interrupted(e.method, sent=False) from None  # nothing was pasted
        try:
            self._keys("ctrl+v")
        except Interrupted as e:
            if not e.sent:
                raise
            return self._answered()

    @_acting
    def upload(self, files, id=None, name=None, role=None, timeout=5.0):
        """Give files to a file input (or to the button that opens the file picker): no picker ever shows."""
        self.stop()
        self.acted = True
        cli, sid = self._act()
        files = [files] if isinstance(files, (str, os.PathLike)) else list(files)
        paths = [str(pathlib.Path(f).resolve()) for f in files]
        missing = [p for p in paths if not os.path.isfile(p)]
        if missing:
            raise FileNotFoundError(f"not found: {missing}")
        rec = self._rec(id, name, role)
        self._verify(rec)
        esid = self._sid(rec)
        if (self._on(esid, rec["backend_id"], _JS_TAG) or "") == "input:file":
            done = f"{len(paths)} file(s) set on {self._desc(rec)}"
            try:
                cli.call("DOM.setFileInputFiles", {"files": paths, "backendNodeId": rec["backend_id"]},
                         session_id=esid)
            except Interrupted as e:
                if not e.sent:
                    raise
                return "\n".join(p for p in (done, self._answered()) if p)
            return done
        self.chooser = None
        sessions = [sid, *self.frames]
        for s in sessions:
            try:
                cli.call("Page.setInterceptFileChooserDialog", {"enabled": True}, session_id=s, timeout=3)
            except CDPError:
                pass
        try:
            self.click(rec["id"])
            end = time.monotonic() + timeout
            while self.chooser is None and not self.dlg and time.monotonic() < end:
                cli.pump(0.1)
            if self.chooser is None:
                if self.dlg:
                    raise PageDialog(f"clicking {self._desc(rec)} opened a dialog, no file picker: "
                                     f"{self._dialog_line()}")
                raise TimeoutError(f"clicking {self._desc(rec)} opened no file picker")
            ch = self.chooser
            if ch.get("mode") == "selectSingle" and len(paths) > 1:
                raise ValueError("this picker takes one file")
            cli.call("DOM.setFileInputFiles", {"files": paths, "backendNodeId": ch["backendNodeId"]},
                     session_id=ch.get("_session") or sid)
        finally:
            for s in sessions:
                try:
                    cli.call("Page.setInterceptFileChooserDialog", {"enabled": False}, session_id=s, timeout=3)
                except Exception:
                    pass
        return f"{len(paths)} file(s) given to the picker of {self._desc(rec)}"

    def dialog(self, accept=True, text=None):
        """Answer the page's confirm/prompt/beforeunload dialog (alerts are accepted on their own)."""
        cli, _ = self._act(allow_dialog=True)
        cli.pump(0.05)
        if not self.dlg:
            return "(no dialog open)"
        d = self.dlg
        if d.get("type") == "beforeunload" and accept and not self.confirmed:
            raise GuardBlocked("accepting 'leave page' discards the page's unsaved edits: ask the user, then "
                               "run(..., confirm=True)")
        prm = {"accept": bool(accept)}
        if text is not None:
            prm["promptText"] = str(text)
        cli.call("Page.handleJavaScriptDialog", prm, session_id=d["_session"])
        self.dlg = None
        self.acted = True
        return f'{d.get("type", "dialog")} "{_clip(d.get("message", ""), 100)}" {"accepted" if accept else "dismissed"}'

    def js(self, expr, frame=None):
        """Evaluate JavaScript in the attached tab (or in the cross-origin frame whose URL contains `frame`)."""
        cli, sid = self._act()
        if frame:
            fl = str(frame).lower()
            sid = next((s for s, f in self.frames.items() if fl in f["url"].lower() or fl in f["target_id"].lower()),
                       None)
            if sid is None:
                raise LookupError(f"no cross-origin frame matching {frame!r}: "
                                  f"{[f['url'][:60] for f in self.frames.values()]}")
        try:
            r = cli.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True,
                                              "userGesture": True}, session_id=sid, timeout=30,
                         until=lambda: self.dlg is not None)
        except Interrupted:
            raise RuntimeError(f"the script opened a page dialog: {self._dialog_line()}") from None
        if "exceptionDetails" in r:
            ex = r["exceptionDetails"]
            raise RuntimeError(f"js error: {(ex.get('exception') or {}).get('description') or ex.get('text')}")
        res = r.get("result", {})
        return res["value"] if "value" in res else res.get("description")

    # --- screenshot / marks / OCR ---

    @_acting
    def capture_image(self, region=None):
        """Screenshot of the tab's viewport -> (PIL image in CSS px, box (x0, y0, x1, y1) in viewport coords)."""
        from PIL import Image
        cli, sid = self._act()
        data = cli.call("Page.captureScreenshot", {"format": "jpeg", "quality": 80, "optimizeForSpeed": True},
                        session_id=sid, timeout=20)["data"]
        img = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
        if self._dpr is None:
            try:
                self._dpr = float(cli.call("Runtime.evaluate", {"expression": "devicePixelRatio", "returnByValue": True},
                                           session_id=sid, timeout=3)["result"]["value"]) or 1.0
            except Exception:
                self._dpr = 1.0
        if abs(self._dpr - 1.0) > 0.01:  # a visible window on a scaled monitor: back to CSS px
            img = img.resize((round(img.width / self._dpr), round(img.height / self._dpr)))
        if region:
            x0, y0, x1, y1 = map(round, region)
            return img.crop((x0, y0, x1, y1)), (x0, y0, x1, y1)
        return img, (0, 0, img.width, img.height)

    @_acting
    def mark_items(self, limit=60, max_calls=600):
        """[(id, box)] of interactive nodes of the latest snapshot inside the viewport (Set-of-Marks)."""
        tid, top = self.active["target_id"], self.active["session_id"]
        _, _, vw, vh = self._metrics(top)
        offs, items, calls = {}, [], 0
        for i in sorted(self.reg.current.get(tid, ())):
            rec = self.reg.rec[i]
            if rec["role"] not in INTERACTIVE or rec["role"] == "document" or rec.get("backend_id") is None:
                continue
            sid = rec.get("session_id") or top
            calls += 1
            if calls > max_calls:
                break
            try:
                if sid not in offs:
                    offs[sid] = self._origin(sid)[:2]
                boxes = self._quads(sid, rec["backend_id"])
            except Exception:
                continue
            if not boxes:
                continue
            ox, oy = offs[sid]
            x0, y0, x1, y1 = boxes[0]
            b = (x0 + ox, y0 + oy, x1 + ox, y1 + oy)
            if b[2] <= 0 or b[3] <= 0 or b[0] >= vw or b[1] >= vh:
                continue
            items.append((i, tuple(round(v) for v in b)))
            if len(items) >= limit:
                break
        return items

    def make_shot(self, region=None, max_edge=1280, with_grid=False, marks=False, quality=70):
        if marks:
            self._snap()
        img, box = self.capture_image(region)
        items = self.mark_items() if marks else None
        return vision.make_shot_from_img(img, box, max_edge, with_grid, items, quality,
                                         space=f"tab:{self.active['target_id']}")

    @_acting
    def _ocr_lines(self, region=None, pixel=False, scale=2.0):
        """OCR of the tab's viewport (or a region of it, CSS px) rendered at scale: real glyphs at twice the size,
        not upscaled pixels, lossless -> ([(line, [(word, box)])] with boxes in CSS px of the region, region box)."""
        from PIL import Image
        cli, sid = self._act()
        sx, sy, vw, vh = self._metrics(sid)
        x0, y0, x1, y1 = (0.0, 0.0, float(vw), float(vh)) if region is None else map(float, region)
        x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(float(vw), x1), min(float(vh), y1)
        if x1 - x0 < 1 or y1 - y0 < 1:
            raise ValueError(f"region {region} is outside the tab's viewport (0, 0, {vw}, {vh})")
        data = cli.call("Page.captureScreenshot", {"format": "png", "clip": {
            "x": sx + x0, "y": sy + y0, "width": x1 - x0, "height": y1 - y0, "scale": scale}},
            session_id=sid, timeout=20)["data"]
        img = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
        f = img.width / (x1 - x0)  # rendered px per CSS px (a visible window adds its DPR)
        lines = vision.ocr_image(img, 1.0, None, pixel)
        return ([(t, [(w, tuple(v / f for v in b)) for w, b in ws]) for t, ws in lines],
                (round(x0), round(y0), round(x1), round(y1)))

    def ocr(self, region=None, pixel=False):
        lines, box = self._ocr_lines(region, pixel)
        return vision.format_ocr(lines, box[:2])

    def find_text(self, text, region=None, pixel=False, label=None):
        lines, box = self._ocr_lines(region, pixel)
        return vision.match_ocr_text(lines, text, box[:2], label)

    def site(self):
        """Host of the attached tab (memory notes key)."""
        if not self.active:
            return "browser"
        return urllib.parse.urlparse(self.active["url"]).hostname or "browser"

    def done(self):
        """Task over: stop routing to the tab (the browser stays up, invisible, with its logins)."""
        self._release()
        self.detach_active()

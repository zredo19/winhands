"""Rules about browsers: shortcuts, window menus, blank pages and private windows."""
import os, re


BROWSERS = {"brave.exe", "chrome.exe", "msedge.exe", "opera.exe", "vivaldi.exe", "chromium.exe", "thorium.exe"}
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

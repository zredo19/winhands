"""What the modules around the live desktop share: settings, errors and small rules about names, keys and programs."""
import os, re

from .tree import CANVAS_ROLES, CONTAINERS, DROP, INTERACTIVE
OPEN_WAIT = 3.0   # s an action waits for a name= that the action before it may still be opening
ACTED_LATELY = 5.0  # s after an action in which its effect may still be on the way
EXACT_WAIT = 0.6  # s to let the exact name show up before taking one that differs in accents
BLANK_WAIT = 1.5  # s a page may stay blank while it is drawn again
SHOW_UP = 1.0     # s after an action before "it is not there" can mean "it is gone" (a spinner takes a moment)
ROLE_NAMES = frozenset(r.replace(" ", "") for r in INTERACTIVE | DROP | CANVAS_ROLES | CONTAINERS | {
    "text", "menu", "tab", "data grid", "progress bar", "calendar", "app bar", "header", "semantic zoom",
    "textbox", "input", "textfield", "field", "link", "radio", "dropdown", "select", "statictext", "tab list", "switch", "row", "cell", "heading", "option", "dialog"})
SHELL_HOSTS = {"shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe"}  # toasts, flyouts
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


# ---------- live desktop ----------

P_RID, P_RECT, P_TYPE, P_NAME, P_FOCUS, P_ENABLED = 30000, 30001, 30003, 30005, 30008, 30010
P_INVOKE, P_EXPAND_OK, P_SCROLL_OK, P_SEL_OK, P_TOGGLE_OK, P_VALUE_OK, P_LEGACY_OK = 30031, 30028, 30034, 30036, 30041, 30043, 30090
P_VALUE, P_READONLY, P_EXPAND, P_SELECTED, P_TOGGLE = 30045, 30046, 30070, 30079, 30086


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

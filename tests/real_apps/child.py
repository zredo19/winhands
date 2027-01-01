"""The side of tests/test_real_apps.py that runs on the hidden desktop: python child.py <scenario> <json arguments>."""
import ctypes
import ctypes.wintypes as wt
import http.server
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.environ.get("WH_SRC") or str(pathlib.Path(__file__).resolve().parents[2]))  # WH_SRC: another version
DIR = pathlib.Path.cwd()
LOG = open(DIR / "child.log", "w", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = LOG


def _here():
    """Window station and desktop of this process."""
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    u.GetProcessWindowStation.restype = u.GetThreadDesktop.restype = ctypes.c_void_p
    names = []
    for h in (u.GetProcessWindowStation(), u.GetThreadDesktop(k.GetCurrentThreadId())):
        buf = ctypes.create_unicode_buffer(128)
        u.GetUserObjectInformationW(ctypes.c_void_p(h), 2, buf, 256, None)
        names.append(buf.value)
    return "\\".join(names)


assert _here() == os.environ["WH_DESKTOP"], _here()              # never on the user's desktop

from winhands import clipboard, inputs, server, winapi  # noqa: E402


def _no_real_input(*events):
    raise AssertionError("real input was about to be sent")



inputs._raw = _no_real_input                                      # SendInput belongs to the user's desktop
clipboard._CLIP_MUTEX_NAME = f"Local\\winhands-clipboard-real-{os.getpid()}"
if os.environ["WH_OWN_CLIPBOARD"] == "1":
    # In a station that is not the user's no window counts as visible, not even a shown one: its own style tells
    for m in {id(m._u32): m for m in (winapi, inputs, server)}.values():
        m._u32.IsWindowVisible = lambda h, _u=m._u32: bool(_u.GetWindowLongW(h, -16) & 0x10000000)  # WS_VISIBLE
else:                                                             # the clipboard here is the user's
    def _no_clipboard(*a, **k):
        raise AssertionError("the user's clipboard was about to be used")
    for n in ("_open_clip", "_PasteOffer", "_clip_save", "_clip_set", "_clip_set_transient", "_clip_offer", "_clip_get"):
        assert hasattr(clipboard, n), n
        setattr(clipboard, n, _no_clipboard)
server.HOOKS.start = server.HOOKS.stop = lambda *a, **k: None     # no global hot key nor hooks


def until(fn, what, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError(f"waited {timeout} s for {what}")


def window(title):
    return until(lambda: next((h for h in winapi._top_hwnds() if winapi._title(h).startswith(title)), 0), f"window {title!r}")


def run(code, confirm=False, timeout=40):
    """The run() tool, as an agent calls it -> its text."""
    t = time.perf_counter()
    out = str(server._submit(server._exec, code, confirm, timeout=timeout)[0])
    print(f">>> {code}   ({time.perf_counter() - t:.2f} s, confirm={confirm})\n{out}\n")
    return out


def error(out):
    """The exception that ended a run, as 'Type: text', or ''."""
    if "ERROR: " not in out:
        return ""
    lines = out.split("ERROR: ", 1)[1].split("--- state ---")[0].splitlines()
    return next(ln for ln in reversed(lines) if re.match(r"[\w.]+(:|$)", ln))


def in_front():
    """Another window in front, as when the user works in something else: winhands must act in the background."""
    code = "import tkinter as t; r = t.Tk(); r.title('WHUSER'); r.geometry('200x100+900+20'); r.mainloop()"
    subprocess.Popen([sys.executable, "-c", code])
    h = window("WHUSER")
    winapi._u32.SetForegroundWindow(h)
    time.sleep(0.2)
    print("in front:", winapi._title(winapi._u32.GetForegroundWindow()))


# ---------- the desktop app ----------

class App:
    def __init__(self, title="WHAPP"):
        self.at = 0
        for n in ("one.txt", "two.txt"):
            (DIR / n).write_text("x")
        subprocess.Popen([os.environ["WH_APP"], str(DIR), title])
        self.places(self.wait("ready"))
        self.h = window(title)

    def places(self, line):
        got = line.split()
        self.native = int(got[1])
        self.files, self.target, self.chip, self.bin, self.ping, self.cursor = (
            tuple(map(int, p.split(","))) for p in got[2:])

    def lines(self):
        try:
            return (DIR / "app.log").read_text(encoding="utf-8").splitlines()
        except (FileNotFoundError, PermissionError):
            return []

    def wait(self, start, timeout=15):
        """The next line that starts so, after the last one waited for."""
        def look():
            for i, ln in enumerate(self.lines()[self.at:], self.at):
                if ln.startswith(start):
                    self.at = i + 1
                    return ln
        return until(look, f"{start!r} from the app; it said {self.lines()[-8:]}", timeout)

    def tell(self, cmd, answer):
        self.at = len(self.lines())
        tmp = DIR / "app.tmp"
        tmp.write_text(cmd)
        until(lambda: not (DIR / "app.cmd").exists(), "the last command", 20)
        os.replace(tmp, DIR / "app.cmd")
        return self.wait(answer, 20)

    def read(self):
        self.tell("read", "read")
        lines = self.lines()
        got = dict(ln[5:].split("=", 1) for ln in lines if ln.startswith("text "))
        got["chip"] = [ln for ln in lines if ln.startswith("chip ")][-1]
        return got


# ---------- the browser page ----------

PAGE = """<!doctype html><meta charset=utf-8><title>%(title)s</title><style>#box{width:90%%;height:80px;border:1px solid;
display:block}</style><h1>%(title)s</h1>%(box)s<button id=send aria-label=%(button)s>%(button)s</button><div id=log></div><script>
let n=0;const box=document.getElementById('box'), sent=[], keys=[], chat=%(chat)s;
const text=()=>box.value??box.innerText, tell=()=>fetch('/state',{method:'POST',body:JSON.stringify({n:++n,text:text(),sent,keys})});
const send=()=>{sent.push(text());if(box.value!==undefined)box.value='';else box.textContent='';tell()};
box.addEventListener('keydown',e=>{keys.push(e.key);if(chat&&e.key=='Enter'&&!e.shiftKey){e.preventDefault();send()}tell()});
box.addEventListener('input',tell);document.getElementById('send').onclick=send;
const block=ms=>{const t=performance.now()+ms;while(performance.now()<t);};
(async()=>{for(;;){try{const c=await(await fetch('/cmd')).json();
if(c.busy){await fetch('/busy',{method:'POST'});block(c.busy)}
if(c.clear){box.value!==undefined?box.value='':box.textContent='';sent.length=keys.length=0;box.blur()}
await tell();await fetch('/done',{method:'POST'})}catch(e){}}})();tell()</script>"""
BOXES = {"textarea": "<textarea id=box aria-label=Message></textarea>",
         "plain": "<div id=box contenteditable aria-label=Message></div>",
         "editable": "<div id=box contenteditable role=textbox aria-multiline=true aria-label=Message></div>"}


class Page:
    def __init__(self, title, box="textarea", chat=True, html=None):
        self.cmds, self.busy_now, self.done, self.state = queue.Queue(), threading.Event(), threading.Event(), {}
        page = (html or PAGE % {"title": title, "box": BOXES[box], "chat": "true" if chat else "false",
                                "button": "Send" if chat else "Save"}).encode()
        me = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, body=b"{}", kind="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/cmd":
                    self.answer(json.dumps(me.cmds.get()).encode())
                else:
                    self.answer(page if self.path == "/" else b"", "text/html")

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/state":
                    new = json.loads(body)                        # (two requests can arrive in the other order)
                    if new["n"] > me.state.get("n", 0):
                        me.state = new
                self.answer()
                {"/busy": me.busy_now, "/done": me.done}.get(self.path, threading.Event()).set()

        class Server(http.server.ThreadingHTTPServer):
            request_queue_size = 64

        self.srv = Server(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/"

    def open(self, title):
        subprocess.Popen([os.environ["WH_CHROME"], f"--user-data-dir={DIR / 'profile'}", "--no-first-run",
                          "--no-default-browser-check", "--disable-sync", "--window-size=900,650", "--window-position=40,40",
                          f"--app={self.url}"])
        self.h = window(title)
        until(lambda: self.state, "the page")
        return self.h

    def busy(self, ms):
        self.busy_now.clear()
        self.done.clear()
        self.cmds.put({"busy": ms})
        assert self.busy_now.wait(15)

    def clear(self):
        self.done.clear()
        self.cmds.put({"clear": 1})
        assert self.done.wait(30)

    def settled(self, quiet=0.6):
        """The page's state once it has not changed for a while."""
        last, since = None, time.monotonic()
        while time.monotonic() - since < quiet:
            now = json.dumps(self.state)
            if now != last:
                last, since = now, time.monotonic()
            time.sleep(0.02)
        return json.loads(last)


SCENARIOS = {}


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


def look(h):
    return str(server._submit(server._observe, h, "tree", None, False, False, 4, 0.25, 1280)[0])


class Trap:
    """Calls busy() once, when armed, just before mod.name(*a) runs and match(*a) holds: it blocks the app at a moment
    that a test cannot hit from outside, such as after winhands found the field and before its text is sent."""
    def __init__(self, mod, name, busy, match=lambda *a: True):
        real, self.armed = getattr(mod, name), False

        def call(*a, **k):
            if self.armed and match(*a):
                self.armed = False
                busy()
            return real(*a, **k)
        setattr(mod, name, call)


# ---------- 1. Enter in chats ----------

@scenario
def enter(title, box, chat):
    """Every way to press Enter, without and with the user's yes."""
    p = Page(title, box, chat)
    h = p.open(title)
    in_front()
    look(h)
    got = {}
    calls = {"press": "press('enter')", "ctrl+enter": "press('ctrl+enter')", "key": "key('enter')", "vkey": "vkey('enter')",
             "hold": "hold('enter', 0.05)", "key_down": "key_down('enter')", "vtext": "vtext('bye\\n')", "type_keys": "type_keys('bye\\n')",
             "type enter": "type('bye', role='edit', name='Message', enter=True)"}
    for name, code in calls.items():
        for yes in (False, True):
            if yes and name in ("ctrl+enter", "hold", "key_down"):  # not sent to a background window, or no Enter for a chat
                continue
            p.clear()
            run("type('hola', role='edit', name='Message')")
            before = p.settled()
            err = error(run(code, confirm=yes))
            after = p.settled()
            got[f"{name}{' yes' if yes else ''}"] = {"before": before["text"], "error": err, **after}
    return got


@scenario
def enter_in_a_plain_box(title):
    """A chat whose box is a contenteditable without a role, in the user's browser and in winhands' own."""
    p = Page(title, "plain", True)
    h = p.open(title)
    in_front()
    look(h)
    got = {}
    try:
        for where in ("open", "own"):
            if where == "own":
                p = Page(title, "plain", True)                    # two pages on one server would mix their answers
                run(f"browser({p.url!r}, kind='chrome')", confirm=True)
                until(lambda: p.state, "the page")
            for yes in (False, True):
                p.clear()
                typed = error(run("click(name='Message'); type('hola')"))
                err = error(run("key('enter')", confirm=yes))
                got[where + (" yes" if yes else "")] = {"typed": typed, "error": err, **p.settled()}
    finally:
        run("browser(close=True)", confirm=True)
    return got


@scenario
def breaks(title, box, chat):
    """type() and paste() with line breaks in a browser: pasted whole. Needs a clipboard of its own."""
    p = Page(title, box, chat)
    h = p.open(title)
    look(h)
    got = {}
    for name, code in {"type": "type('uno\\ndos', role='edit', name='Message')",
                       "type focused": "type('uno\\ndos')", "paste": "paste('uno\\ndos', role='edit', name='Message')",
                       "set_value": "set_value(role='edit', name='Message', value='uno\\ndos')"}.items():
        p.clear()
        if name == "type focused":
            run("click(role='edit', name='Message')")
        err = error(run(code))
        got[name] = {"error": err, **p.settled()}
    return got


@scenario
def enter_in_desktop_app(title="WHAPP"):
    """A plain multi-line editor of a desktop app."""
    app = App(title)
    in_front()
    look(app.h)
    got = {}
    for name, code in {"type": "type('uno\\ndos', name='notes')", "vtext": "vtext('uno\\ndos')",
                       "press": "vtext('uno'); press('enter'); vtext('dos')", "key": "vtext('uno'); key('enter'); vtext('dos')"}.items():
        app.tell("clear", "cleared")
        app.tell("focus notes", "focused")
        err = error(run(code))
        got[name] = {"error": err, "text": app.read()["notes"]}
    return got


@scenario
def enter_headless(title):
    """winhands' own invisible browser."""
    p = Page(title, "textarea", True)
    got = {}
    try:
        run(f"browser({p.url!r}, kind='chrome')", confirm=True)
        until(lambda: p.state, "the page")
        for name, code in {"key": "key('enter')", "type enter": "type('bye', name='Message', enter=True)",
                           "type keys": "type('uno\\ndos', name='Message', keys=True)",
                           "type": "type('uno\\ndos', name='Message')"}.items():
            for yes in (False, True):
                p.clear()
                run("type('hola', name='Message')")
                err = error(run(code, confirm=yes))
                got[f"{name}{' yes' if yes else ''}"] = {"error": err, **p.settled()}
    finally:
        run("browser(close=True)", confirm=True)
    return got


@scenario
def border():
    """Where the border is in the Z-order of Windows, while the user goes from one window to the other. A desktop that is
    never shown has no window in front: the scenario says which one is."""
    from winhands.overlay import Overlay
    app = App()
    in_front()
    user = window("WHUSER")
    ov = Overlay()
    assert ov.ready.wait(10) and ov.hwnd
    server.state["overlay"] = ov
    ov.gate, ov.window_gate = server._cursor_visible, server._window_visible_gate
    u, front = winapi._u32, [user]
    server._u32.GetForegroundWindow = lambda: front[0]

    def under():
        """The first window under the border that is not part of it; 0 when there is no border."""
        z = [h for h in winapi._top_hwnds() if u.IsWindowVisible(h)]
        mine = [i for i, h in enumerate(z) if h in ov.windows]
        if not mine:
            return "none"
        below = z[max(mine) + 1] if max(mine) + 1 < len(z) else 0
        whole = mine == list(range(mine[0], mine[0] + len(mine)))
        return {app.h: "app", user: "user"}.get(below, str(below)) + ("" if whole else ", split")

    def go(h):
        u.SetWindowPos(h, 0, 0, 0, 0, 0, 0x13)                     # to the top, as when the user picks it
        front[0] = h
        time.sleep(1.0)
        return {app.h: "app", user: "user"}[h] + " in front: " + under()
    look(app.h)
    got = {"failed": error(run("set_value(name='notes', value='hi')"))}
    until(lambda: under() != "none", "the border")                  # its first drawing loads numpy and Pillow
    got["worked"] = [go(user), go(app.h), go(user), go(app.h)]
    run("done()")
    time.sleep(1.5)
    got["done"] = under()
    go(user)
    look(user)
    server._overlay_end(ov, False, False)                          # as the observe tool does
    time.sleep(2.5)
    got["looked"] = under()
    ov.close()
    return got


# ---------- 2. text and a busy app ----------

@scenario
def busy_app(ms, how, fields, whens=("before", "at message")):
    """The UI thread sleeps for `ms`, from just before the call or from the moment the text itself is sent."""
    import uiautomation
    app = App()
    in_front()
    look(app.h)

    def busy():
        app.tell(f"busy {ms}", "busy")
    traps = [Trap(uiautomation.ValuePattern, "SetValue", busy), Trap(inputs, "vtext", busy),
             Trap(inputs._u32, "SendMessageTimeoutW", busy, lambda h, msg, *a: msg == 0x00C2)]  # EM_REPLACESEL
    got = {}
    for field in fields:
        for when in whens:
            app.tell("clear", "cleared")
            app.tell(f"focus {field}", "focused")
            target = f"id={edit_id(app)}" if field == "native" else f"name={field!r}"
            code = {"type": f"type('invoice 42', {target})", "vtext": "type('invoice 42')",
                    "set_value": f"set_value({target}, value='invoice 42')"}[how]
            if when == "before":
                busy()
            else:
                for t in traps:
                    t.armed = True
            t0 = time.monotonic()
            err = error(run(code, timeout=60))
            took = time.monotonic() - t0
            assert when == "before" or not all(t.armed for t in traps), "the text was sent in a way nobody expected"
            for t in traps:
                t.armed = False
            app.wait("free", 40)
            time.sleep(0.5)
            got[f"{field}, {when}"] = {"error": err, "took": round(took, 1), "text": app.read()[field]}
    return got


def edit_id(app):
    """Id of the classic Edit control, which has no name."""
    return next(ln.split()[0] for ln in look(app.h).splitlines() if ln.split()[1:3] == ["edit", "(settable)"])


@scenario
def busy_page(ms, box, when):
    """The page's own thread in a busy loop, from before the call or from the moment the text is sent."""
    p = Page("Notes", box, False)
    h = p.open("Notes")
    in_front()
    look(h)
    write = Trap(inputs, "vtext", lambda: p.busy(ms))
    got = {}
    for name, code in {"type": "type('invoice 42', role='edit', name='Message')", "type focused": "type('invoice 42')",
                       "set_value": "set_value(role='edit', name='Message', value='invoice 42')"}.items():
        p.clear()
        if name == "type focused":
            run("click(role='edit', name='Message')")
        p.done.clear()
        if when == "before":
            p.busy(ms)
        else:
            write.armed = True
        err = error(run(code))
        assert write.armed is False and p.done.wait(30)
        got[name] = {"error": err, **p.settled()}
    return got


OLD = "what the user had copied"


@scenario
def busy_paste(ms, where, box="textarea"):
    """Ctrl+V into something that is busy from just before it: long text and line breaks go that way."""
    import win32clipboard as c
    text = "line one\\nline two of the invoice 42"
    got = {}
    if where == "app":
        t = App()
        codes = {f: f"paste('{text}')" for f in ("native", "field", "notes", "rich")}
        busy = Trap(inputs, "vkey", lambda: t.tell(f"busy {ms}", "busy"), lambda spec, *a: spec == "ctrl+v")
        real = inputs.edit_insert

        def edit_insert(*a, **k):                                 # a classic Edit gets the text without Ctrl+V
            if busy.armed:
                busy.armed = False
                t.tell(f"busy {ms}", "busy")
            return real(*a, **k)
        inputs.edit_insert = edit_insert
    else:
        t = Page("Notes", box, False)
        t.open("Notes")
        codes = {"type": f"type('{text}', role='edit', name='Message')", "paste": f"paste('{text}', role='edit', name='Message')",
                 "replace": f"paste('{text}', role='edit', name='Message', replace=True)"}
        busy = Trap(inputs, "vkey", lambda: t.busy(ms), lambda spec, *a: spec == "ctrl+v")
    look(t.h)
    for name, code in codes.items():
        c.OpenClipboard()
        c.EmptyClipboard()
        c.SetClipboardText(OLD, c.CF_UNICODETEXT)
        c.CloseClipboard()
        if where == "app":
            t.tell("clear", "cleared")
            t.tell(f"focus {name}", "focused")
        else:
            t.clear()
        busy.armed = True
        err = error(run(code))
        assert not busy.armed
        if where == "app":
            t.wait("free", 30)
            time.sleep(0.5)
            shown = t.read()[name].replace("\\n", "\n")
        else:
            assert t.done.wait(30)
            shown = t.settled(1)["text"]
        c.OpenClipboard()
        got[name] = {"error": err, "text": shown, "clipboard": c.GetClipboardData(c.CF_UNICODETEXT)}
        c.CloseClipboard()
    return got


# ---------- 3. a drag that is stopped ----------

def drag(app, a, b, stop_at=None):
    """Drag from a to b with run(); stop it as Ctrl+Alt+Q does once `stop_at` of the path is done."""
    def middle(r):
        return (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
    (x0, y0), (x1, y1) = a if len(a) == 2 else middle(a), middle(b)
    seen = inputs.notify_move

    def watch(x, y):
        seen(x, y)
        if stop_at is not None and server.state["acting"] and abs(x - x0) >= abs(x1 - x0) * stop_at > 0:
            server.state["killed"] = True
            server._interrupt(server.Killed)
    inputs.notify_move = watch
    try:
        return error(run(f"drag([({x0}, {y0}), ({x1}, {y1})])"))
    finally:
        inputs.notify_move = seen


@scenario
def stopped_drag(kind, under=False):
    """under: the window lies so that its drop target is where the mouse cursor is. Nobody moves the cursor."""
    app = App()
    in_front()
    got = {}
    for name, stop_at in (("stopped", 0.5), ("stopped over the target", 0.95), ("stopped at once", 0.02), ("finished", None)):
        app.places(app.tell("home", "home"))
        if under:
            app.places(app.tell("under", "under"))
        look(app.h)
        row = (app.files[0] + 25, app.files[1] + 12)
        a, b = (app.chip, app.bin) if kind == "own" else (row, app.target)
        n = len(app.lines())
        err = drag(app, a, b, stop_at)
        time.sleep(0.5)
        log = app.lines()[n:]
        state = app.read()
        n = len(app.lines())
        run("click(name='Ping')")
        time.sleep(0.3)
        got[name] = {"error": err, "chip": state["chip"], "held": sorted(map(str, inputs.held)), "log": log,
                     "usable": "ping" in app.lines()[n:]}
    return got


DRAG_PAGE = """<!doctype html><meta charset=utf-8><title>Board</title><style>*{margin:0;user-select:none}div{position:absolute;
width:120px;height:60px;background:orange}#zone{left:500px;top:200px;width:300px;height:250px;background:pink}</style>
<div id=zone>zone</div><div id=card draggable=%(html5)s style="left:60px;top:80px">card</div>
<button id=send style="position:absolute;top:500px">Ping</button><script>
let n=0;const log=[], $=i=>document.getElementById(i), box=i=>{const r=$(i).getBoundingClientRect(),d=devicePixelRatio;
return[r.left*d,r.top*d,r.right*d,r.bottom*d].map(Math.round)};
const say=t=>{log.push(t);tell()}, tell=()=>fetch('/state',{method:'POST',body:JSON.stringify({n:++n,log,card:box('card'),zone:box('zone')})});
const c=$('card'), z=$('zone'), over=e=>{const r=z.getBoundingClientRect();return e.clientX>r.left&&e.clientX<r.right&&e.clientY>r.top&&e.clientY<r.bottom};
if(%(html5)s){c.ondragstart=e=>{e.dataTransfer.setData('text','x');say('start')};c.ondragend=e=>say('end '+e.dataTransfer.dropEffect);
z.ondragover=e=>e.preventDefault();z.ondrop=e=>{e.preventDefault();say('DROPPED')}}
else{let on=0;c.onpointerdown=e=>{on=1;c.setPointerCapture(e.pointerId);say('start')};c.onpointerup=e=>{if(!on)return;on=0;
const inside=e.clientX>=0&&e.clientY>=0&&e.clientX<innerWidth&&e.clientY<innerHeight;say('end '+(over(e)?'DROPPED':inside?'DROPPED ON BOARD':'outside'))}}
$('send').onclick=()=>say('ping');tell()</script>"""


@scenario
def stopped_drag_in_a_page(html5):
    """In a Chrome window. html5: Chrome hands it to Windows' own drag and drop; the zone lies under the mouse cursor."""
    p = Page("Board", html=DRAG_PAGE % {"html5": "true" if html5 else "false"})
    h = p.open("Board")
    in_front()
    look(h)
    u, got = inputs._u32, {}
    for name, stop_at in (("stopped", 0.5), ("stopped at once", 0.1), ("finished", None)):
        pt = wt.POINT(0, 0)
        content = until(lambda: ctypes.windll.user32.FindWindowExW(wt.HWND(h), None, "Chrome_RenderWidgetHostHWND", None), "page")
        ctypes.windll.user32.ClientToScreen(wt.HWND(content), ctypes.byref(pt))
        at = lambda r: (r[0] + pt.x, r[1] + pt.y, r[2] + pt.x, r[3] + pt.y)
        if html5 and name == "stopped":
            cur, r, zone = wt.POINT(), wt.RECT(), at(p.state["zone"])
            u.GetCursorPos(ctypes.byref(cur))
            u.GetWindowRect(h, ctypes.byref(r))
            ctypes.windll.user32.SetWindowPos(wt.HWND(h), None, r.left + cur.x - (zone[0] + zone[2]) // 2,
                                              r.top + cur.y - (zone[1] + zone[3]) // 2, 0, 0, 0x0015)
            time.sleep(0.5)
            pt = wt.POINT(0, 0)
            ctypes.windll.user32.ClientToScreen(wt.HWND(content), ctypes.byref(pt))
        n = len(p.state["log"])
        err = drag(None, at(p.state["card"]), at(p.state["zone"]), stop_at)
        log = p.settled()["log"][n:]
        look(h)
        run("click(name='Ping')")
        got[name] = {"error": err, "log": log, "usable": p.settled()["log"][-1] == "ping"}
    return got


if __name__ == "__main__":
    try:
        server.state["ready"] = True
        result = SCENARIOS[sys.argv[1]](**json.loads(sys.argv[2]))
    except BaseException:
        result = {"error": traceback.format_exc()}
    tmp = pathlib.Path(os.environ["WH_OUT"] + ".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, os.environ["WH_OUT"])
    LOG.flush()
    os._exit(0)

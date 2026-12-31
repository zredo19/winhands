"""Background keys and clicks against a real Chrome window. Only on CI: it opens a browser window on the desktop."""
import ctypes
import os
import pathlib
import subprocess
import time

import pytest

import winhands
from winhands import inputs, uia

CHROME = pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
pytestmark = pytest.mark.skipif(not os.environ.get("GITHUB_ACTIONS") or not CHROME.exists(),
                                reason="opens a real browser window: CI only")
PAGE = """<!doctype html><title>x</title><style>*{margin:0;box-sizing:border-box}input{display:block;width:100%;height:50vh}
</style><input id=a autofocus><input id=b><script>const k=[];const t=()=>document.title=
'WH '+k.join(' ')+'|'+a.value+'|'+b.value+'|'+document.activeElement.id+'|';
addEventListener('keydown',e=>{k.push(e.key);t()});for(const e of['input','focusin','click'])addEventListener(e,t);
a.focus();t()</script>"""


def _title(h):
    buf = ctypes.create_unicode_buffer(600)
    ctypes.windll.user32.GetWindowTextW(h, buf, 600)
    return buf.value


def _until(fn, what, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError(what())


def test_keys_clicks_and_text_arrive_once_and_in_order_in_real_chrome(tmp_path, monkeypatch):
    monkeypatch.setattr(inputs, "check", None)
    page = tmp_path / "p.html"
    page.write_text(PAGE, encoding="utf-8")
    p = subprocess.Popen([str(CHROME), f"--user-data-dir={tmp_path / 'profile'}", "--no-first-run",
                          "--no-default-browser-check", "--window-size=900,700", f"--app={page.as_uri()}"])
    try:
        h = _until(lambda: next((x for x in winhands.winapi._top_hwnds() if _title(x).startswith("WH ")), 0),
                   lambda: f"no window: {[_title(x) for x in winhands.winapi._top_hwnds()]}")
        time.sleep(1)
        for k in ("a", "down", "enter", "esc", "b", "left", "backspace"):
            inputs.vkey(k, hwnd=h)
        want = "WH a ArrowDown Enter Escape b ArrowLeft Backspace|b||a|"
        _until(lambda: _title(h).startswith(want), lambda: f"{_title(h)!r} instead of {want!r}", 10)
        r = ctypes.wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(h, ctypes.byref(r))
        x, y = (r.left + r.right) // 2, r.top + (r.bottom - r.top) * 4 // 5
        inputs.vclick_at(x, y, hwnd=h)
        inputs.vtext("hola", hwnd=h)                             # right after the click, without waiting
        _until(lambda: "|b|hola|b|" in _title(h), lambda: f"text after the click: {_title(h)!r}", 10)
    finally:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        time.sleep(1)


def test_own_invisible_browser_reads_a_page_with_a_menu(tmp_path, monkeypatch):
    from winhands import cdp
    monkeypatch.setattr(cdp, "HOME", tmp_path / "browser")
    monkeypatch.setattr(cdp, "_DEAD_PORTS", {})
    page = tmp_path / "menu.html"
    page.write_text("<title>Menu page</title><ul><li><a href='#'>Home</a></li><li><button>Send it</button></li></ul>"
                    "<input id=i aria-label=Field value='typed text'>", encoding="utf-8")
    c = cdp.CDPDesk()
    c.confirmed = True
    try:
        c.browser(page.as_uri(), kind="chrome")
        text = c.observe()["text"]
        assert "Home" in text and "Send it" in text, text
        assert c.find(role="button", name="Send it", raw=True)
        c.js("document.getElementById('i').focus()")
        assert c.copy() == "typed text"
    finally:
        c.browser(close=True)

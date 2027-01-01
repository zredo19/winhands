"""winhands against real programs: Chrome with a throwaway profile and a small WinForms app (tests/real_apps/app.cs).
Everything runs on a desktop that is never shown (tests/real_apps/host.py): no window appears, the focus, the mouse and
the clipboard of whoever uses the PC are not touched. Only with WINHANDS_REAL_APPS=1; about ten minutes in all.
SendInput does not work there, so drag(real=True) and the other helpers that need the user's screen are not covered.
Do not run two of these at once with -k paste: they would share the hidden clipboard."""
import os
import pathlib
import sys

import pytest

if os.environ.get("WINHANDS_REAL_APPS") != "1":
    pytest.skip("opens real programs on a hidden desktop: WINHANDS_REAL_APPS=1", allow_module_level=True)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "real_apps"))
import host  # noqa: E402

browser = pytest.mark.skipif(host.CHROME is None, reason="no Chrome nor Edge")
PASTED = "line one\nline two of the invoice 42"
MINE = "what the user had copied"
GUARDED, REAL = "winhands.common.GuardBlocked", "winhands.inputs.ForegroundBlocked"


@pytest.fixture(scope="session")
def app(tmp_path_factory):
    if not host.CSC.exists():
        pytest.skip("no C# compiler")
    return host.build_app(tmp_path_factory.mktemp("app"))


# ---------- 1. Enter in chats ----------

@browser
@pytest.mark.parametrize("box", ["textarea", "editable"])
def test_enter_in_a_chat_page_asks_and_sends_only_with_a_yes(tmp_path, box):
    got = host.run("enter", tmp_path, title="WhatsApp", box=box, chat=True, timeout=110)
    for name, r in got.items():
        if name.endswith(" yes"):
            assert not r["error"] and len(r["sent"]) == 1 and not r["text"].strip(), (name, r)
        else:
            assert r["error"].startswith(GUARDED) and r["sent"] == [] and r["text"].strip() == "hola", (name, r)
            assert "Enter" not in r["keys"], (name, r)


@browser
def test_enter_in_a_plain_page_does_not_ask(tmp_path):
    for name, r in host.run("enter", tmp_path, title="Notes", box="textarea", chat=False, timeout=110).items():
        if name in ("hold", "key_down"):                          # real keys: refused for another reason
            assert r["error"].startswith(REAL), (name, r)
        else:
            assert not r["error"] and r["keys"].count("Enter") == 1, (name, r)


def test_enter_in_a_desktop_editor_does_not_ask(tmp_path, app):
    for name, r in host.run("enter_in_desktop_app", tmp_path, app).items():
        assert r == {"error": "", "text": "uno\\ndos"}, name


@browser
def test_enter_in_the_invisible_browser_asks(tmp_path):
    got = host.run("enter_headless", tmp_path, title="WhatsApp", timeout=110)
    for name in ("key", "type enter", "type keys"):
        assert got[name]["error"].startswith(GUARDED) and got[name]["sent"] == [], name
        assert not got[name + " yes"]["error"] and len(got[name + " yes"]["sent"]) == 1, name
    assert got["type"]["text"] == "uno\ndos" and got["type"]["sent"] == []


@browser
def test_paste_of_line_breaks_in_a_chat_page_sends_nothing(tmp_path):
    for name, r in host.run("breaks", tmp_path, title="WhatsApp", box="textarea", chat=True, own_clipboard=True).items():
        assert not r["error"] and r["text"] == "uno\ndos" and r["sent"] == [], (name, r)


@browser
def test_enter_in_a_chat_with_another_name_asks(tmp_path):
    got = host.run("enter", tmp_path, title="Soporte", box="textarea", chat=True, timeout=110)
    assert not [name for name, r in got.items() if not name.endswith(" yes") and r["sent"]]


@browser
def test_enter_in_a_chat_box_without_a_role_asks(tmp_path):
    got = host.run("enter_in_a_plain_box", tmp_path, title="Soporte", timeout=100)
    for where in ("open", "own"):
        assert not got[where]["typed"] and got[where]["error"].startswith(GUARDED) and got[where]["sent"] == [], got
        assert not got[where + " yes"]["error"] and len(got[where + " yes"]["sent"]) == 1, got


def test_a_document_with_the_name_of_a_chat_app_does_not_ask(tmp_path, app):
    got = host.run("enter_in_desktop_app", tmp_path, app, title="Signal processing notes")
    assert not [name for name, r in got.items() if r["error"]]


def test_the_border_stays_on_the_window_in_use_and_leaves_one_only_looked_at(tmp_path, app):
    got = host.run("border", tmp_path, app)
    assert got == {"failed": "", "worked": ["user in front: app", "app in front: app"] * 2, "done": "none", "looked": "none"}


# ---------- 2. text and a busy app ----------

@pytest.mark.parametrize("how, ms, fields", [
    ("type", 1500, ["native", "field", "notes", "rich"]), ("vtext", 1500, ["native", "field", "notes", "rich"]),
    ("set_value", 1500, ["native", "field", "notes", "rich"]),
    ("type", 4500, ["native", "field"]), ("set_value", 4500, ["native", "rich"]), ("vtext", 4500, ["field", "rich"])])
def test_text_reaches_a_busy_desktop_app_once(tmp_path, app, how, ms, fields):
    for name, r in host.run("busy_app", tmp_path, app, ms=ms, how=how, fields=fields, timeout=110).items():
        if r["error"]:  # a classic Edit that does not confirm in 3 s: said, and never written twice
            assert name == "native, at message" and ms > 3000 and "InputNotDelivered" in r["error"], (name, r)
            assert r["text"] in ("", "invoice 42"), (name, r)
        else:
            assert r["text"] == "invoice 42", (name, r)


def test_text_reaches_once_an_app_that_is_busy_for_longer_than_windows_waits(tmp_path, app):
    got = host.run("busy_app", tmp_path, app, ms=23000, how="type", fields=["field"], whens=["at message"], timeout=110)
    assert got["field, at message"]["text"] == "invoice 42", got


@browser
@pytest.mark.parametrize("box", ["textarea", "editable"])
@pytest.mark.parametrize("when, ms", [("before", 1000), ("at write", 3000)])
def test_text_reaches_a_busy_page_once(tmp_path, box, when, ms):
    for name, r in host.run("busy_page", tmp_path, ms=ms, box=box, when=when, timeout=110).items():
        assert r["text"] == "invoice 42", (name, r)
        assert not r["error"] or "look before you write it again" in r["error"], (name, r)


@pytest.mark.parametrize("ms", [1, 3000, 5000])
def test_paste_reaches_a_busy_desktop_app_once(tmp_path, app, ms):
    for name, r in host.run("busy_paste", tmp_path, app, ms=ms, where="app", own_clipboard=True).items():
        assert r == {"error": "", "text": PASTED, "clipboard": MINE}, name


@browser
def test_paste_reaches_a_busy_page_once(tmp_path):
    for name, r in host.run("busy_paste", tmp_path, ms=3000, where="page", own_clipboard=True).items():
        assert r == {"error": "", "text": PASTED, "clipboard": MINE}, name


@browser
def test_paste_into_a_page_that_is_busy_for_too_long_says_so(tmp_path):
    """And the page never gets what the user had copied instead."""
    for name, r in host.run("busy_paste", tmp_path, ms=10000, where="page", own_clipboard=True, timeout=110).items():
        assert "paste timed out" in r["error"] and r["text"] in ("", PASTED) and r["clipboard"] == MINE, (name, r)


# ---------- 3. a drag that is stopped ----------

def _stopped(name):
    return name.startswith("stopped")


def test_a_stopped_drag_in_a_desktop_app_drops_nothing(tmp_path, app):
    got = host.run("stopped_drag", tmp_path, app, kind="own")
    for name, r in got.items():
        assert r["usable"] and r["held"] == [] and r["chip"].endswith("capture=False"), (name, r)
        end = [ln for ln in r["log"] if ln.startswith("own end")]
        assert len(end) == 1 and ("outside" if _stopped(name) else "DROPPED IN BIN") in end[0], (name, r)
        assert r["error"].startswith("winhands.server.Killed") == _stopped(name), (name, r)


def test_a_background_drag_never_drops_files_under_the_users_cursor(tmp_path, app):
    """Windows' own drag and drop looks at the real mouse: before, it dropped at once whatever the cursor was on."""
    for name, r in host.run("stopped_drag", tmp_path, app, kind="ole", under=True).items():
        assert "ole start" in r["log"] and "ole DROPPED" not in r["log"], (name, r)
        assert any(ln.startswith("ole Cancel") for ln in r["log"]), (name, r)
        assert r["usable"] and r["held"] == [] and r["chip"].endswith("capture=False"), (name, r)
        assert "DragNotDone" in r["error"] or _stopped(name) and "Killed" in r["error"], (name, r)


@browser
def test_a_stopped_pointer_drag_in_a_page_drops_nothing(tmp_path):
    for name, r in host.run("stopped_drag_in_a_page", tmp_path, html5=False).items():
        assert r["log"] == ["start", "end outside" if _stopped(name) else "end DROPPED"] and r["usable"], (name, r)


@browser
def test_an_html5_drag_in_a_background_window_is_cancelled(tmp_path):
    for name, r in host.run("stopped_drag_in_a_page", tmp_path, html5=True).items():
        assert r["log"] == ["start", "end none"] and r["usable"] and r["error"], (name, r)

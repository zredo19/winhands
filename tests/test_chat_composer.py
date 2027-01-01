"""A chat with a name we do not know is told by its message box with a Send button."""
import pytest

from winhands import cdp, common, uia
from winhands.tree import chat_boxes, is_chat


def n(role, name, rect=(0, 0, 0, 0)):
    return {"role": role, "name": name, "rect": rect}


DOC = n("document", "page", (0, 100, 1000, 900))
BAR = n("edit", "Address and search bar", (200, 40, 800, 70))
BOX = n("edit", "Message", (20, 800, 800, 850))


@pytest.mark.parametrize("send", ["Send", "Enviar", "Enviar mensaje", "Send message", "Send (Enter)", "Send now"])
def test_box_with_send_at_its_right(send):
    assert chat_boxes([BAR, DOC, n("edit", "Email", (20, 200, 400, 230)), BOX, n("button", send, (820, 800, 880, 850))]) == [BOX]


def test_the_only_box_with_send_under_it():
    assert chat_boxes([BAR, DOC, n("edit", "Search", (20, 110, 200, 140)), BOX, n("button", "Send", (20, 855, 80, 880))]) == [BOX]


@pytest.mark.parametrize("nodes", [
    [BAR, DOC, n("edit", "Name", (20, 200, 400, 230)), BOX, n("button", "Send", (20, 855, 80, 880))],       # contact form
    [BAR, DOC, BOX, n("button", "Send", (20, 200, 80, 230))],                                               # far away
    [n("edit", "Body", (100, 200, 900, 800)), n("edit", "Subject", (100, 150, 900, 180)), n("button", "Send", (20, 200, 90, 260))],  # mail
    [BAR, DOC, BOX, n("button", "Send file", (820, 800, 880, 850))],
    [BAR, DOC, BOX, n("button", "Save", (820, 800, 880, 850))],
    [BAR, DOC, n("button", "Send", (820, 110, 880, 140))],                                                  # the address bar is no box
    [DOC, n("edit", "Buscar", (20, 800, 800, 850)), n("button", "Enviar", (820, 800, 880, 850))],
])
def test_not_a_chat(nodes):
    assert chat_boxes(nodes) == []


def test_without_positions_only_a_single_box_counts():           # winhands' own browser gives none
    box, send = n("edit", "Message"), n("button", "Send")
    assert chat_boxes([n("document", "x"), box, send]) == [box]
    assert chat_boxes([n("document", "x"), n("edit", "Email"), box, send]) == []


def test_the_title_counts_only_where_it_names_the_app():
    assert not is_chat("notepad.exe", "Signal processing notes") and not is_chat("WINWORD.EXE", "Teams budget")
    assert is_chat("firefox.exe", "WhatsApp") and is_chat("ApplicationFrameHost.exe", "WhatsApp") and is_chat("", "Slack | general")


def _support_page(monkeypatch, focused=None):
    """A desk whose last snapshot of window 7 is a chat called 'Soporte', with a search box."""
    from types import SimpleNamespace
    nodes = [BAR, DOC, n("edit", "Buscar", (20, 110, 200, 140)), BOX, n("button", "Send", (820, 800, 880, 850))]
    rec = {i: {**x, "rid": (i,), "focused": x["name"] == focused} for i, x in enumerate(nodes)}
    monkeypatch.setattr(uia.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    d = uia.Desk.__new__(uia.Desk)
    d.reg = SimpleNamespace(rec=rec, current={7: set(rec)})
    return d, {r["name"]: r for r in rec.values()}


@pytest.mark.parametrize("field, focused, asks", [
    ("Message", None, True), ("Buscar", None, False), ("Address and search bar", None, False),    # the call names the field
    (None, "Message", True), (None, None, True), (None, "Buscar", False), (None, "Address and search bar", False)])
def test_enter_asks_only_when_it_goes_to_the_message_box(monkeypatch, field, focused, asks):
    d, by_name = _support_page(monkeypatch, focused)
    if asks:
        with pytest.raises(common.GuardBlocked):
            d._enter_asks(7, "chrome.exe", "Soporte", by_name.get(field))
    else:
        d._enter_asks(7, "chrome.exe", "Soporte", by_name.get(field))


def test_the_invisible_browser_asks_too():
    from types import SimpleNamespace
    c = cdp.CDPDesk.__new__(cdp.CDPDesk)
    rec = {1: {**n("edit", "Message"), "rid": 1}, 2: {**n("button", "Send"), "rid": 2}, 3: {**n("combo box", "Search"), "rid": 3}}
    c.__dict__.update(confirmed=False, active={"title": "Soporte", "url": "http://x", "target_id": "t"},
                      reg=SimpleNamespace(rec=rec, current={"t": set(rec)}), _rec=lambda i, name, role: rec[i])
    with pytest.raises(common.GuardBlocked):
        c._chat_guard()
    with pytest.raises(common.GuardBlocked):
        c._chat_guard((1, None, None))
    c._chat_guard((3, None, None))

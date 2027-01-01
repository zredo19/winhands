"""A chat with a name we do not know is told by its message box with a Send button."""
import pytest

from types import SimpleNamespace

from winhands import cdp, common, server, uia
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
    assert is_chat("firefox.exe", "WhatsApp") and is_chat("librewolf.exe", "WhatsApp") and is_chat("ApplicationFrameHost.exe", "WhatsApp") and is_chat("", "Slack | general")


class COMError(Exception):
    pass


def _support_page(monkeypatch, focused=None):
    """A desk whose window 7 is a chat called 'Soporte', with a search box."""
    nodes = [n("window", "Soporte", (0, 0, 1000, 900)), BAR, DOC, n("edit", "Buscar", (20, 110, 200, 140)), BOX,
             n("button", "Send", (820, 800, 880, 850))]
    nodes = [{**x, "rid": (i,), "focused": x["name"] == focused, "children": []} for i, x in enumerate(nodes)]
    nodes[0]["children"] = nodes[1:]
    monkeypatch.setattr(uia.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.winapi, "_title", lambda h: "Soporte")
    monkeypatch.setattr(uia, "_needs_wake", lambda t: False)
    d = uia.Desk.__new__(uia.Desk)
    d.__dict__.update(deny=[], canvas={}, flat={}, _window=lambda h: h, _is_ghost=lambda h: False, _plain_boxes=lambda h: [],
                      _tree=lambda w, g: nodes[0], confirmed=False)
    return d, {x["name"]: x for x in nodes}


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


def test_the_page_is_read_when_enter_is_pressed_and_not_before(monkeypatch):
    d, _ = _support_page(monkeypatch)
    d.flat[7] = [n("window", "Soporte")]                          # the last look: no Send button yet
    with pytest.raises(common.GuardBlocked):
        d._enter_asks(7, "chrome.exe", "Soporte")


def test_a_page_that_cannot_be_read_is_not_taken_for_no_chat(monkeypatch):
    d, by_name = _support_page(monkeypatch)

    def busy(w, g):
        raise COMError()
    d._tree = busy
    with pytest.raises(common.GuardBlocked, match="could not be read"):
        d._enter_asks(7, "chrome.exe", "Soporte")
    monkeypatch.setattr(uia.winapi, "_class_name", lambda h: "Notepad")
    d._enter_asks(7, "notepad.exe", "notes")                      # there only the known names matter
    d._tree = lambda w, g: [][0]
    with pytest.raises(IndexError):                               # a mistake of ours is not hidden
        d._enter_asks(7, "notepad.exe", "notes")


def test_a_denied_window_and_the_one_of_the_user_are_never_read(monkeypatch):
    d, by_name = _support_page(monkeypatch)
    d._tree = lambda w, g: pytest.fail("read")
    d.deny = ["soporte"]
    d._enter_asks(7, "chrome.exe", "Soporte")
    d.deny, read = [], []
    d.foreground_info = lambda: {"hwnd": 8, "exe": "chrome.exe", "title": "Bank"}
    d._info = lambda w: {"hwnd": 7, "exe": "chrome.exe", "title": "Soporte"}
    d._nodes_now = lambda h: read.append(h) or []
    d._chat_guard(7, real=True)
    assert read == [7]


def test_with_real_input_the_named_field_counts_also_when_its_window_is_in_front(monkeypatch):
    d, by_name = _support_page(monkeypatch, focused="Message")
    d.foreground_info = d._info = lambda *a: {"hwnd": 7, "exe": "chrome.exe", "title": "Soporte"}
    d._chat_guard(7, real=True, rec=by_name["Buscar"])
    with pytest.raises(common.GuardBlocked):
        d._chat_guard(7, real=True, rec=by_name["Message"])


def _own_browser(nodes):
    c = cdp.CDPDesk.__new__(cdp.CDPDesk)
    nodes = [{"focused": False, **x, "rid": i} for i, x in enumerate(nodes)]
    c.__dict__.update(confirmed=False, active={"title": "Soporte", "url": "http://x", "target_id": "t"},
                      _read_page=lambda: (None, nodes), _rec=lambda i, name, role: nodes[i])
    return c


def test_the_invisible_browser_asks_too():
    page = [n("edit", "Message"), n("button", "Send"), n("combo box", "Search")]
    c = _own_browser(page)
    with pytest.raises(common.GuardBlocked):
        c._chat_guard()
    with pytest.raises(common.GuardBlocked):
        c._chat_guard((0, None, None))
    c._chat_guard((2, None, None))
    _own_browser([*page[:2], {**page[2], "focused": True}])._chat_guard()       # the keyboard is in the search box


def test_the_invisible_browser_shows_an_editable_box_without_a_role():
    def raw(i, role, name="", parent=None, kids=(), **props):
        return {"nodeId": i, "role": {"value": role}, "name": {"value": name}, "parentId": parent, "childIds": list(kids),
                "backendDOMNodeId": int(i), "properties": [{"name": k, "value": {"value": v}} for k, v in props.items()]}
    flat = cdp.all_nodes(cdp.build_ax_tree([
        raw("1", "RootWebArea", "Soporte", kids="24"), raw("2", "generic", parent="1", kids="3", editable="richtext"),
        raw("3", "generic", parent="2", editable="richtext"), raw("4", "button", "Send", parent="1")]))
    assert [x["backend_id"] for x in flat if x.get("editable")] == [2]
    assert len(chat_boxes(flat)) == 1


def test_the_window_of_the_action_counts_and_not_the_last_one_looked_at(monkeypatch):
    d = SimpleNamespace(_act_pending=True)
    monkeypatch.setattr(server, "state", {"acting": True, "desk": d, "worked": set()})
    monkeypatch.setattr(server, "_show_on", lambda h: server.state.update(cursor_hwnd=h))
    server._target_used(5)                                        # click(...) in A
    server._target_used(9)                                        # observe(B)
    assert server.state["worked"] == {5}

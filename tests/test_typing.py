"""Typing is checked before Enter, find() names the same element under another role, info() reads one element whole."""
from types import SimpleNamespace

import pytest

import winhands
from winhands import uia

URL = "https://example.com/sites/a/_api/web/lists?$select=Id,Title&$filter=Id eq 5"
BAR = "Barra de direcciones y de búsqueda"


def _set(value):
    return lambda box, text: box.__setitem__("v", value(text) if callable(value) else value)


def _typing(monkeypatch, name, value, paste=None, vtext=None, on_key=None, rect=(100, 40, 600, 68), focused_now=False,
            **more):
    """A Chromium field with a live value: paste(box, text), vtext(box, text) and on_key(box, key) change box["v"]."""
    box, events, now = {"v": value}, [], [0.0]

    def add(b, t):
        b["v"] += t

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._reset_wake = lambda h=None: None
    d._chat_guard = lambda *a, **k: None
    rec = {"hwnd": 9, "role": "edit", "name": name, "settable": True, "rect": rect, **more}
    d._id = lambda i, n, r: 10
    d._checked = lambda i: (rec, {"rect": rec["rect"], "role": "edit"})
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._require_focus = lambda *a: None
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=focused_now, IsPassword=False, Name=name,
                                       GetValuePattern=lambda: SimpleNamespace(Value=box["v"]))
    d._wait_focus = lambda r, timeout=0.4: True

    def fake_paste(text, **kw):
        events.append("paste")
        (paste or add)(box, text)

    def fake_vtext(text, hwnd=None):
        events.append("vtext")
        (vtext or add)(box, text)

    def fake_key(spec, hwnd=None, **kw):
        events.append(spec)
        if on_key:
            on_key(box, spec)
        elif spec == "backspace":
            box["v"] = ""

    d.paste = fake_paste
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "notify_move", lambda x, y: None)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **k: None)
    monkeypatch.setattr(uia.inputs, "vkey", fake_key)
    monkeypatch.setattr(uia.inputs, "vtext", fake_vtext)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    return d, box, events


def test_address_bar_never_gets_enter_with_a_cut_address(monkeypatch):
    cut = _set(lambda t: t[:25])  # the site root: a valid address, and the wrong one
    d, box, events = _typing(monkeypatch, BAR, "old.com", paste=cut, vtext=cut)
    with pytest.raises(RuntimeError, match="Enter was not pressed"):
        d.type(URL, id=10, enter=True)
    assert "enter" not in events


def test_address_bar_gets_enter_once_the_retry_holds_it_all(monkeypatch):
    d, box, events = _typing(monkeypatch, BAR, "old.com", paste=_set(lambda t: t[:25]))
    d.type(URL, id=10, enter=True)
    assert box["v"] == URL and events[-1] == "enter" and events.count("enter") == 1


def test_address_bar_with_old_text_left_is_not_a_match(monkeypatch):
    mixed = _set(lambda t: "old.com" + t)
    d, box, events = _typing(monkeypatch, BAR, "old.com", paste=mixed, vtext=mixed)
    with pytest.raises(RuntimeError, match="address bar"):
        d.type(URL, id=10, enter=True)
    assert "enter" not in events


def test_address_bar_drops_the_browsers_own_completion(monkeypatch):
    def key(box, spec):  # the completion is selected: Delete removes it
        if spec == "delete":
            box["v"] = "example.com"

    d, box, events = _typing(monkeypatch, BAR, "", paste=_set(lambda t: t + "/inbox/old"), on_key=key)
    d.type("example.com", id=10, enter=True)
    assert box["v"] == "example.com" and events[-2:] == ["delete", "enter"]


def test_type_tells_when_a_field_did_not_take_the_text(monkeypatch):
    d, box, events = _typing(monkeypatch, "Monto", "250", vtext=lambda b, t: None)
    with pytest.raises(RuntimeError, match="was not written"):
        d.type("260", id=10, enter=True)
    assert "enter" not in events


def test_type_accepts_a_page_that_formats_or_shows_no_value(monkeypatch):
    d, box, events = _typing(monkeypatch, "Monto", "1.000", vtext=_set("1.000.260"))
    d.type("260", id=10, enter=True)
    assert events == ["vtext", "enter"]
    d, box, events = _typing(monkeypatch, "Monto", "260", vtext=_set("260"))  # it selects its text on focus
    d.type("260", id=10, enter=True)
    assert events == ["vtext", "enter"]
    # the 1 px field where a terminal or code editor catches the keys never shows one: cannot tell
    d, box, events = _typing(monkeypatch, "Terminal input", "", vtext=lambda b, t: None, rect=(100, 40, 101, 58))
    d.type("hola", id=10, enter=True)
    assert events == ["vtext", "enter"]


def test_type_tells_when_an_empty_field_stays_empty_and_waits_for_a_slow_page(monkeypatch):
    d, box, events = _typing(monkeypatch, "Nombre", "", vtext=lambda b, t: None)
    with pytest.raises(RuntimeError, match="was not written"):
        d.type("Juan Perez", id=10, enter=True)
    assert "enter" not in events
    d, box, events = _typing(monkeypatch, "Nombre", "", vtext=lambda b, t: None)
    slow, naps = uia.time.sleep, []

    def sleep(s):
        naps.append(s)
        slow(s)
        if len(naps) == 8:
            box["v"] = "Juan Perez"
    monkeypatch.setattr(uia.time, "sleep", sleep)
    d.type("Juan Perez", id=10, enter=True)
    assert events == ["vtext", "vtext", "enter"]                         # the last letter apart: see _type_into_empty


def test_a_field_of_the_page_called_address_is_not_the_address_bar(monkeypatch):
    d, box, events = _typing(monkeypatch, "Email address", "", frame=False)
    d._beside_user = lambda h: True                         # the user is in another window of the browser
    d.type("ana@x.com", id=10)
    assert box["v"] == "ana@x.com" and events == ["vtext", "vtext"]
    d, box, events = _typing(monkeypatch, "Email address", "", frame=True)
    d._beside_user = lambda h: True
    with pytest.raises(uia.inputs.UserInFront):
        d.type("ana@x.com", id=10)


def test_type_never_checks_or_shows_a_password(monkeypatch):
    for before in ("", "\u2022\u2022"):
        d, box, events = _typing(monkeypatch, "Clave", before, vtext=_set("\u2022" * 6))
        ctl = d._ctl(None)
        ctl.IsPassword = True
        d._ctl = lambda r: ctl
        d.type("s3cret", id=10, enter=True)
        assert events == ["vtext", "enter"]


def test_a_long_address_whose_value_is_cut_by_the_browser_is_accepted(monkeypatch):
    long = "https://example.com/" + "a" * 900
    d, box, events = _typing(monkeypatch, BAR, "", paste=_set(lambda t: t[:500]))
    d.type(long, id=10, enter=True)
    assert events == ["ctrl+a", "paste", "enter"]


def test_find_names_the_same_element_under_another_role():
    d = object.__new__(uia.Desk)
    box = {"role": "group", "name": "Buscar", "value": "", "hwnd": 9, "rect": (0, 0, 9, 9)}
    d.resolve = lambda: SimpleNamespace(NativeWindowHandle=9)
    d.flat, d.before = {9: [box]}, {9}
    d._snap = lambda w: (None, [box])
    d._wins = lambda: {}
    d.reg = SimpleNamespace(id_of=lambda n: 4, current={9: {4}}, rec={4: box})
    out = d.find(role="edit", name="Buscar")
    assert out.startswith("(none)") and '4 group "Buscar"' in out
    assert d.find(role="edit", name="Buscar", raw=True) == []
    assert d.find(role="edit", name="Otra cosa") == "(none)"
    with pytest.raises(LookupError, match='group "Buscar"'):
        d._id(None, "Buscar", "edit")


def test_info_tells_whether_it_is_enabled_and_focused_now(monkeypatch):
    d, _, _ = _typing(monkeypatch, "Guardar", "", enabled=False, focused=False)
    d._checked(10)[0]["el"] = SimpleNamespace(CurrentIsEnabled=1, CurrentHasKeyboardFocus=1)
    got = d.info(10)
    assert got["enabled"] is True and got["focused"] is True


def test_info_reads_one_element_whole(monkeypatch):
    d, box, _ = _typing(monkeypatch, "x" * 900, "250")
    got = d.info(10)
    assert got["name"] == "x" * 900 and got["value"] == "250"
    assert got["rect"] == (100, 40, 600, 68) and got["role"] == "edit"


LINES = "Set(a, 1);\nSet(b, 2);\nSet(c, 3)"


@pytest.mark.parametrize("text, before, after", [
    ("3/5/2026", "", "03/05/2026"),                         # the page writes the zeros
    ("260.00", "", "260"),
    (", d", "abc", ""),                                     # a tag field that turns the text into a chip
    (LINES, "x", "Set(c, 3)"), (LINES, "x", "x")])          # a code editor shows only some lines
def test_type_accepts_a_field_that_changes_what_it_shows(monkeypatch, text, before, after):
    d, box, events = _typing(monkeypatch, "Campo", before, vtext=_set(after), paste=_set(after))
    d.type(text, id=10, enter=True)
    assert events[-1] == "enter"


@pytest.mark.parametrize("text, before, after", [("260", "", "26"), ("hola mundo", "a ", "a hola m")])
def test_type_tells_when_a_field_took_only_the_start(monkeypatch, text, before, after):
    d, box, events = _typing(monkeypatch, "Campo", before, vtext=_set(after), focused_now=True)
    with pytest.raises(RuntimeError, match="was not written"):
        d.type(text, id=10, enter=True)
    assert "enter" not in events


def test_an_editable_document_is_not_checked_by_its_value_the_address(monkeypatch):
    d, box, events = _typing(monkeypatch, "Cuerpo", "https://a.example/", vtext=lambda b, t: None, role="document")
    d.type("hola", id=10, enter=True)
    assert events == ["vtext", "enter"]


def test_type_accepts_boxes_that_share_a_code_and_tags(monkeypatch):
    d, box, events = _typing(monkeypatch, "Digito 1", "", vtext=_set("1"))  # the page moved on to the next box
    d.type("123456", id=10, enter=True)
    assert events[-1] == "enter"
    d, box, events = _typing(monkeypatch, "Etiqueta", "", vtext=lambda b, t: None)
    d.type("foo,", id=10)
    assert events == ["vtext", "vtext"]


def _page_that_takes_it(n):
    """A field that submits by itself with its character number n, and empties."""
    def vtext(b, t):
        b["n"] = b.get("n", 0) + len(t)
        b["v"] = "" if b["n"] >= n else b["v"] + t
    return vtext


def test_type_accepts_a_field_that_submits_by_itself_and_empties(monkeypatch):
    d, box, events = _typing(monkeypatch, "Codigo", "", vtext=_page_that_takes_it(6))
    assert "Enter was not pressed" in d.type("123456", id=10, enter=True)
    assert box["n"] == 6 and box["v"] == ""                              # written once
    assert "enter" not in events                                         # it would go to what the page shows next


def test_an_empty_field_that_shows_nothing_is_not_told_to_be_written_again(monkeypatch):
    d, box, events = _typing(monkeypatch, "Codigo", "", vtext=lambda b, t: None)
    with pytest.raises(RuntimeError, match="was not written.*may have taken it") as e:
        d.type("123456", id=10)
    assert "set_value" not in str(e.value)


def test_enter_is_pressed_after_a_text_that_became_a_tag(monkeypatch):
    d, box, events = _typing(monkeypatch, "Para", "", vtext=_page_that_takes_it(10))
    d.type("ana@x.com,", id=10, enter=True)
    assert box["v"] == "" and events[-1] == "enter"

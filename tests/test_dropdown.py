"""set_value() on a drop-down list picks an option: no text is typed, no key reaches a closed list."""
from types import SimpleNamespace

import pytest

import winhands
from winhands import uia


def _list(monkeypatch, names, value, disabled=(), opens=True, enabled=True, text=False):
    """A <select> of a Chromium page, driven by posted keys -> (desk, box, keys sent)."""
    box, keys = {"v": value, "open": False, "at": None}, []
    usable = [n for n in names if n not in disabled]

    def option(n):
        return SimpleNamespace(Name=n, IsEnabled=n not in disabled, ControlTypeName="ListItemControl", GetChildren=list,
                               GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=n == box["v"]))
    menu = SimpleNamespace(ControlTypeName="ListControl", GetChildren=lambda: [option(n) for n in names])
    rec = {"hwnd": 9, "role": "combo box", "name": "Fruta", "settable": True, "enabled": enabled, "rect": (0, 0, 90, 20)}
    ctl = SimpleNamespace(
        GetPattern=lambda p: object() if text else None, GetChildren=lambda: [menu] if box["open"] else [],
        GetValuePattern=lambda: SimpleNamespace(Value=box["v"]),
        GetExpandCollapsePattern=lambda: SimpleNamespace(ExpandCollapseState=int(box["open"])))
    d = object.__new__(uia.Desk)
    d.stop, d.confirmed, d.flat = lambda: None, False, {9: []}
    d._id, d._checked, d._ctl = lambda i, n, r: 10, lambda i: (rec, {"rect": rec["rect"]}), lambda r: ctl
    d._top_of, d._snap, d._reset_wake = lambda r: None, lambda w: (None, []), lambda h=None: None

    def click(i):
        box.update(open=opens, at=usable.index(box["v"]) if box["v"] in usable else None)
    d.click = click

    def vkey(k, times=1, hwnd=None, activate=True):
        keys.append((k, times))
        assert box["open"], f"{k} sent to a closed list"
        assert not activate, "hearing it is active closes the list"
        if k in ("down", "up"):
            box["at"] = min(max(box["at"] + (times if k == "down" else -times), 0), len(usable) - 1)
        elif k == "home":
            box["at"] = 0
        elif k == "enter":
            box.update(v=usable[box["at"]], open=False)
        elif k == "escape":
            box["open"] = False
    now = [0.0]
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", vkey)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    return d, box, keys


def test_picks_an_option_far_down_and_back_up(monkeypatch):
    d, box, keys = _list(monkeypatch, [f"op {i}" for i in range(1, 61)], "op 1")
    d.set_value(10, "op 55")
    assert box["v"] == "op 55" and keys == [("down", 54), ("enter", 1)]
    d.set_value(10, "OP  2")                                             # case and spaces do not matter
    assert box["v"] == "op 2" and keys[2:] == [("up", 53), ("enter", 1)] and not box["open"]


def test_the_arrows_skip_disabled_options_and_a_disabled_placeholder(monkeypatch):
    d, box, keys = _list(monkeypatch, ["Elige...", "a", "b", "c"], "Elige...", disabled=("Elige...", "b"))
    d.set_value(10, "c")
    assert box["v"] == "c" and keys == [("home", 1), ("down", 1), ("enter", 1)]


def test_same_value_does_nothing(monkeypatch):
    d, box, keys = _list(monkeypatch, ["a", "b"], "b")
    d.set_value(10, "b")
    assert keys == [] and not box["open"]


@pytest.mark.parametrize("value", ["x", "off"])
def test_an_option_that_is_missing_or_disabled_changes_nothing(monkeypatch, value):
    d, box, keys = _list(monkeypatch, ["a", "b", "off"], "b", disabled=("off",))
    with pytest.raises(LookupError, match="nothing was changed.*'a', 'b', 'off'"):
        d.set_value(10, value)
    assert box["v"] == "b" and not box["open"] and keys == [("escape", 1)]


def test_a_disabled_list_is_told_at_once(monkeypatch):
    d, box, keys = _list(monkeypatch, ["a", "b"], "a", enabled=False)
    with pytest.raises(ValueError, match="disabled"):
        d.set_value(10, "b")
    assert box["v"] == "a" and keys == []


def test_no_key_is_sent_when_the_list_does_not_open(monkeypatch):
    d, box, keys = _list(monkeypatch, ["a", "b"], "a", opens=False)
    with pytest.raises(LookupError, match="none could be read"):
        d.set_value(10, "b")
    assert box["v"] == "a" and keys == []


def test_a_risky_option_needs_confirm(monkeypatch):
    d, box, keys = _list(monkeypatch, ["Ver", "Eliminar"], "Ver")
    with pytest.raises(winhands.common.GuardBlocked):
        d.set_value(10, "Eliminar")
    assert box["v"] == "Ver" and not box["open"]
    d.confirmed = True
    d.set_value(10, "Eliminar")
    assert box["v"] == "Eliminar"


def test_a_combo_box_with_a_text_field_is_still_written(monkeypatch):
    d, box, _ = _list(monkeypatch, ["a"], "a", text=True)
    wrote = []
    d._require_focus = lambda *a: None
    d._write_checked = lambda rec, h, value, write: wrote.append(value)
    d.set_value(10, "zz")
    assert wrote == ["zz"] and not box["open"]


def test_a_click_on_an_option_goes_to_the_window_of_the_list(monkeypatch):
    opt = {"role": "list item", "name": "b", "hwnd": 9, "rect": (0, 40, 90, 60), "children": []}
    combo = {"role": "combo box", "name": "Fruta", "hwnd": 9, "rect": (0, 0, 90, 20), "children": [opt]}
    d, sent = object.__new__(uia.Desk), []
    d.stop, d.confirmed, d.flat = lambda: None, False, {9: [combo, opt]}
    d.reg = SimpleNamespace(id_of=lambda n: 1 if n["role"] == "combo box" else 2)
    d._id, d._checked = lambda i, n, r: 2, lambda i: (opt, {"rect": opt["rect"]})
    d._reset_wake, d._row_center = lambda h=None: None, lambda rec, live: (45, 50)
    d._scroll_if_clipped = lambda rec, live, cy: live
    monkeypatch.setattr(winhands.desk_tree, "stale_reason", lambda *a, **k: None)
    monkeypatch.setattr(winhands.desk_mouse, "stale_reason", lambda *a, **k: None)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, *a, **k: sent.append((x, y, k)))
    shown = {33: (0, 20, 95, 70)}                                        # popup hwnd: rect
    monkeypatch.setattr(winhands.winapi, "_owned", lambda h: list(shown))
    monkeypatch.setattr(winhands.winapi, "_popup_owner", lambda h: 9)

    def rect(h, p):
        p._obj.left, p._obj.top, p._obj.right, p._obj.bottom = shown[h]
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, IsWindowVisible=lambda h: 1, GetWindowRect=rect,
                                                       GetWindowLongW=lambda h, i: 0x00200080))  # a bubble, measured
    d.click(2)
    assert sent == [(45, 50, {"hwnd": 33, "activate": False})]
    shown[33] = (0, 20, 95, 45)                                          # scrolled: the option is not in sight
    with pytest.raises(winhands.common.StaleTarget, match="set_value"):
        d.click(2)
    shown[33] = (30, 5, 300, 200)                                        # a bubble of the browser over a list of the page
    d.click(2)
    shown.clear()                                                        # a list the page draws itself
    d.click(2)
    assert sent[1:] == [(45, 50, {"hwnd": 9})] * 2


def test_a_list_enabled_after_the_last_look_can_be_changed(monkeypatch):
    d, box, _ = _list(monkeypatch, ["a", "b"], "a", enabled=False)
    d._checked(10)[0]["el"] = SimpleNamespace(CurrentIsEnabled=1, CurrentHasKeyboardFocus=0)
    d.set_value(10, "b")
    assert box["v"] == "b"


@pytest.mark.parametrize("before, after, ok", [("+54", "+56", True), ("", "", True), ("+54", "+54", False)])
def test_a_list_drawn_by_the_page_may_show_a_short_label_or_nothing(monkeypatch, before, after, ok):
    d, box, _ = _list(monkeypatch, [], before)
    opt = {"role": "list item", "name": "Chile (+56)", "id": 7}
    d.reg = SimpleNamespace(id_of=lambda n: n["id"])
    d._snap = lambda w: (None, [opt] if box["open"] else [])
    d.click = lambda i: box.update(open=i == 10, v=after if i == 7 else box["v"])
    if ok:
        d.set_value(10, "Chile (+56)")
        assert box["v"] == after and not box["open"]
    else:
        with pytest.raises(RuntimeError, match="after picking"):
            d.set_value(10, "Chile (+56)")


def test_a_search_list_with_a_field_inside_is_written_in_that_field(monkeypatch):
    d, box, _ = _list(monkeypatch, [], "")
    field = {"role": "edit", "name": "interior", "id": 11, "children": []}
    combo = {"role": "combo box", "name": "Fruta", "id": 10, "children": [field]}
    d.flat, d.reg = {9: [combo, field]}, SimpleNamespace(id_of=lambda n: n["id"])
    outer, wrote = d._checked, []
    d._id = lambda i, n, r: i
    d._checked = lambda i: outer(i) if i == 10 else ({"hwnd": 9, "role": "edit", "name": "interior", "settable": True},
                                                     {"rect": (1, 1, 80, 19)})
    d._require_focus = lambda *a: None
    d._write_checked = lambda rec, h, value, write: wrote.append((rec["name"], value))
    d.set_value(10, "nuevo")
    assert wrote == [("interior", "nuevo")] and not box["open"]


@pytest.mark.parametrize("now", ["-", "mW"])
def test_options_that_differ_only_in_case_are_told_apart(monkeypatch, now):
    d, box, _ = _list(monkeypatch, ["-", "mW", "MW"], now)
    d.set_value(10, "MW")
    assert box["v"] == "MW" and not box["open"]


def test_an_option_that_could_be_two_is_not_guessed(monkeypatch):
    d, box, _ = _list(monkeypatch, ["-", "mW", "MW"], "-")
    with pytest.raises(LookupError, match="'mW', 'MW'.*nothing was changed"):
        d.set_value(10, "mw")
    assert box["v"] == "-" and not box["open"]


def test_the_option_already_picked_with_another_case_is_left_alone(monkeypatch):
    d, box, keys = _list(monkeypatch, ["Uno", "Dos"], "Dos")
    d.set_value(10, "DOS")
    assert box["v"] == "Dos" and not box["open"] and "enter" not in [k for k, _ in keys]


def test_the_wrong_option_of_two_alike_is_told(monkeypatch):
    d, box, _ = _list(monkeypatch, ["-", "mW", "MW"], "-")
    monkeypatch.setattr(d, "_pick_with_keys", lambda *a: box.update(v="mW", open=False), raising=False)
    with pytest.raises(RuntimeError, match="shows 'mW' after picking 'MW'"):
        d.set_value(10, "MW")


def test_a_list_of_the_page_that_is_already_open_is_not_touched(monkeypatch):
    """Its options cannot be told from other items of the page, such as those of a side menu."""
    d, box, keys = _list(monkeypatch, [], "Todo")
    d.reg = SimpleNamespace(id_of=lambda n: n["id"])
    d._snap = lambda w: (None, [{"role": "list item", "name": "Reports", "id": 3}])
    clicked = []
    d.click, box["open"] = clicked.append, True
    with pytest.raises(RuntimeError, match="already open.*nothing was changed"):
        d.set_value(10, "Reports")
    assert clicked == keys == [] and box["v"] == "Todo"


def test_a_select_that_is_already_open_is_set(monkeypatch):
    d, box, keys = _list(monkeypatch, ["a", "b"], "a")
    box.update(open=True, at=0)
    d.set_value(10, "b")
    assert box["v"] == "b" and keys == [("down", 1), ("enter", 1)]


def test_an_open_select_that_closes_meanwhile_clicks_nothing(monkeypatch):
    d, box, keys = _list(monkeypatch, ["a", "Reports"], "a")
    d.reg = SimpleNamespace(id_of=lambda n: n["id"])
    d._snap = lambda w: (None, [{"role": "list item", "name": "Reports", "id": 3}])  # a side menu
    clicked, look, n = [], d._own_options, [0]

    def closes(ctl, depth=4):
        n[0] += 1
        box["open"] = n[0] < 2
        return look(ctl, depth)
    d.click, d._own_options, box["open"] = clicked.append, closes, True
    with pytest.raises(RuntimeError, match="closed before picking"):
        d.set_value(10, "Reports")
    assert clicked == keys == []

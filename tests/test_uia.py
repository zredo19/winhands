import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from winhands.uia import (role_name, prune, collapse_lists, Registry, render, diff, canvas_like,
                 stale_reason, risky, flatten)

_rid = iter(range(1000, 10 ** 6))


def n(role, name="", value="", children=(), rid=None, rect=(0, 0, 10, 10), **kw):
    d = {"rid": rid or (next(_rid),), "role": role, "name": name, "value": value, "rect": rect,
         "focused": False, "enabled": True, "selected": None, "checked": None, "expanded": None,
         "settable": False, "scrollable": False, "children": list(children)}
    d.update(kw)
    return d


def test_role_name_from_control_type():
    assert role_name("MenuItemControl") == "menu item"
    assert role_name("EditControl") == "edit"
    assert role_name("TabItemControl") == "tab item"


def test_prune_drops_scrollbars_flattens_unnamed_containers_keeps_named():
    tree = n("window", "App", children=[
        n("pane", children=[n("group", children=[n("button", "OK")])]),     # redundant nesting
        n("scroll bar", "Vertical", children=[n("button", "Line up")]),     # noise
        n("pane", "Sidebar", children=[n("text", "Hi"), n("button", "Go")]),  # named: kept
        n("text"),                                                          # empty leaf
        n("button", enabled=False),                                         # empty disabled
    ])
    out = prune(tree, win_area=10_000)[0]
    kids = out["children"]
    assert [k["role"] for k in kids] == ["button", "pane"]
    assert kids[0]["name"] == "OK" and kids[1]["children"][0]["name"] == "Hi"


def test_prune_merges_single_child_containers_and_hides_container_values():
    tree = n("window", "Explorer", children=[
        n("pane", "Ribbon", children=[n("pane", "Ribbon", children=[
            n("tool bar", "Quick", value="Quick Access Toolbar", settable=True,
              children=[n("button", "A"), n("button", "B")])])]),
        n("group", "Campo", children=[n("text", "8 elementos")]),
    ])
    kids = prune(tree, win_area=1)[0]["children"]
    assert [k["role"] for k in kids] == ["tool bar", "text"]
    assert kids[0]["value"] == "" and kids[0]["settable"] is False


def test_prune_keeps_big_unnamed_canvas():
    tree = n("window", "Paint", rect=(0, 0, 100, 100),
             children=[n("pane", rect=(0, 10, 100, 90), cls="MSPaintView"),
                       n("pane", rect=(0, 0, 100, 100), cls="Intermediate D3D Window")])
    out = prune(tree, win_area=100 * 100)[0]
    assert len(out["children"]) == 1 and out["children"][0].get("canvas") is True


def test_prune_marks_big_named_childless_surface_as_canvas():
    tree = n("window", "Paint", rect=(0, 0, 100, 100), children=[
        n("pane", "Using the brush on the canvas", rect=(0, 20, 100, 95)), n("button", "Save")])
    kids = prune(tree, win_area=100 * 100)[0]["children"]
    assert kids[0].get("canvas") is True and not kids[1].get("canvas")


def test_prune_merges_adjacent_text_leaves():
    tree = n("window", "W", children=[n("text", "Línea 1"), n("text", "UTF-8"), n("button", "B")])
    kids = prune(tree, win_area=1)[0]["children"]
    assert kids[0]["name"] == "Línea 1 · UTF-8" and kids[1]["role"] == "button"


def test_collapse_lists_folds_cells_and_caps_items():
    items = [n("list item", f"file{i}", children=[n("edit", "Tipo", value="Carpeta"),
                                                   n("edit", "Fecha", value=f"0{i % 9 + 1}-2026")])
             for i in range(30)]
    tree = n("list", "Items", children=items)
    out = collapse_lists(tree, max_items=25)
    assert len(out["children"]) == 25 and out["more"] == (25, 30)
    first = out["children"][0]
    assert first["children"] == [] and first["extra"] == ["Carpeta", "01-2026"]


def test_collapse_lists_preserves_interactive_controls_in_rich_list_items():
    q1 = n("list item", "Código de participante *", children=[
        n("text", "Código de participante *"),
        n("edit", "Tu respuesta", settable=True),
    ])
    q2 = n("list item", "SUS 1", children=[
        n("radio button", "1", checked="off"),
        n("radio button", "2", checked="off"),
    ])
    out = collapse_lists(n("list", "Preguntas", children=[q1, q2]))
    assert [c["role"] for c in out["children"][0]["children"]] == ["edit"]
    assert [c["name"] for c in out["children"][1]["children"]] == ["1", "2"]


def test_render_indents_states_value_and_summary():
    reg = Registry()
    edit = n("edit", "Nombre:", value="a.txt", settable=True, focused=True)
    lst = n("list", "Files", children=[n("list item", "x", selected=True)])
    lst["more"] = (1, 7)
    tree = n("window", "Save", children=[edit, n("check box", "Hidden", checked="off"), lst])
    reg.assign(1, flatten(tree))
    lines = render(tree, reg).splitlines()
    assert lines[0] == f'{reg.id_of(tree)} window "Save"'
    assert lines[1] == f'  {reg.id_of(edit)} edit "Nombre:" Value: "a.txt" (focused, settable)'
    assert lines[2].endswith('check box "Hidden" (unchecked)')
    assert lines[4].endswith('list item "x" (selected)')
    assert lines[5] == "    (showing 1-1 of 7; use find())"


def test_registry_ids_stable_and_survive_runtime_id_churn():
    reg = Registry()
    a, b = n("menu item", "File", rid=(1,)), n("button", "OK", rid=(2,))
    reg.assign(10, [a, b])
    ida, idb = reg.id_of(a), reg.id_of(b)
    a2 = n("menu item", "File", rid=(99,))           # same element, fresh RuntimeId
    reg.assign(10, [a2, b])
    assert reg.id_of(a2) == ida and reg.id_of(b) == idb
    assert reg.current[10] == {ida, idb}


def test_registry_reused_runtime_id_for_other_element_gets_new_id():
    # MSAA-proxied UIs (Win32 ribbons) reuse RuntimeIds for different elements after re-layout
    reg = Registry()
    undo, custom = n("button", "Undo", rid=(5,)), n("button", "Customize", rid=(7,))
    reg.assign(1, [undo, custom])
    iu, ic = reg.id_of(undo), reg.id_of(custom)
    custom2, undo2 = n("button", "Customize", rid=(5,)), n("button", "Undo", rid=(8,))
    reg.assign(1, [undo2, custom2])
    assert reg.id_of(undo2) == iu and reg.id_of(custom2) == ic
    assert len(reg.current[1]) == 2                  # never two nodes with one id


def test_diff_added_removed_changed():
    reg = Registry()
    old = n("window", "W", children=[n("button", "A", rid=(1,)), n("edit", "E", rid=(2,)),
                                     n("button", "B", rid=(3,))])
    reg.assign(5, flatten(old))
    before = reg.lines(flatten(old))
    before_ids = {1: reg.id_of(old["children"][2])}
    new = n("window", "W", rid=old["rid"], children=[n("button", "A", rid=(1,)),
                                                     n("edit", "E", value="typed", rid=(2,)),
                                                     n("button", "C", rid=(4,))])
    reg.assign(5, flatten(new))
    out = diff(before, reg.lines(flatten(new))).splitlines()
    b_old, e_new, c_new = old["children"][2], new["children"][1], new["children"][2]
    assert f'- {before_ids[1]} button "B"' in out
    assert f'~ {reg.id_of(e_new)} edit "E" Value: "typed"' in out
    assert f'+ {reg.id_of(c_new)} button "C"' in out
    assert len(out) == 3


def test_diff_no_change():
    assert diff({1: "x"}, {1: "x"}) == "(no change)"


def test_canvas_like():
    few = n("window", "Minecraft", rect=(0, 0, 100, 100), children=[n("button", "Close")])
    assert canvas_like(flatten(few), (0, 0, 100, 100))
    rich = n("window", "Form", children=[n("button", str(i)) for i in range(8)])
    assert not canvas_like(flatten(rich), (0, 0, 100, 100))
    big = n("window", "Paint", children=[n("button", str(i)) for i in range(8)]
            + [n("pane", rect=(0, 0, 90, 90), canvas=True)])
    assert canvas_like(flatten(big), (0, 0, 100, 100))
    doc = n("window", "Chrome", children=[n("document", "Page", children=[n("button", str(i)) for i in range(10)]
            + [n("image", rect=(0, 0, 90, 90), canvas=True)])])
    assert not canvas_like(flatten(doc), (0, 0, 100, 100))


def test_stale_reason():
    rec = {"role": "button", "name": "OK", "rect": (10, 10, 50, 30)}
    assert stale_reason(rec, {"role": "button", "name": "OK", "rect": (10, 10, 50, 30)}) is None
    assert "gone" in stale_reason(rec, None)
    assert "name" in stale_reason(rec, {"role": "button", "name": "Cancel", "rect": (10, 10, 50, 30)})
    moved = {"role": "button", "name": "OK", "rect": (60, 10, 100, 30)}
    assert stale_reason(rec, moved) is None                       # patterns don't care
    assert "moved" in stale_reason(rec, moved, need_rect=True)    # coordinate clicks do


def test_risky_names():
    assert risky("Enviar") and risky("Comprar ahora") and risky("Delete file") and risky("Instalar")
    assert not risky("Guardar") and not risky("Abrir") and not risky("")


def test_cap_lines_truncates_long_dumps():
    from winhands.uia import cap_lines
    out = cap_lines("\n".join(str(i) for i in range(100)), 40).splitlines()
    assert len(out) == 41 and out[-1].startswith("... +60 lines")
    assert cap_lines("a\nb", 40) == "a\nb"


def test_usable_window_skips_broken_and_shell_windows(monkeypatch):
    from winhands import uia

    class Boom:
        NativeWindowHandle = 5
        @property
        def Name(self):
            raise OSError("COM event failed")

    class Toast:
        NativeWindowHandle, Name, ProcessId = 6, "Nueva notificación", 1

    class Empty:
        NativeWindowHandle, Name, ProcessId = 7, "   ", 1
    monkeypatch.setattr(uia, "_exe", lambda pid: "ShellExperienceHost.exe")
    assert uia.Desk._usable(Boom()) is False and uia.Desk._usable(Toast()) is False
    monkeypatch.setattr(uia, "_exe", lambda pid: "explorer.exe")
    assert uia.Desk._usable(Empty()) is False


def test_after_action_skips_tree_diff_on_canvas_windows(monkeypatch):
    from winhands import uia
    d = object.__new__(uia.Desk)

    class Win:
        NativeWindowHandle, Name = 42, "Minecraft"
    d.win, d.before, d.canvas = Win(), {42}, {42: True}
    d._snap_cost, d._canvas_t = {42: 0.2}, {42: 100.0}
    d._hwnds = lambda: [42]
    d._alive = lambda w: True
    d._take = lambda *a, **k: (_ for _ in ()).throw(AssertionError("tree diff on expensive canvas < 2s"))
    out = d.after_action(_clock=lambda: 100.5, _sleep=lambda s: None)
    assert "Minecraft" in out and "skipped" in out
    assert "show()" not in out and "ocr()" not in out

    # Non-sticky canvas: cheap tree (<60 ms) re-reads and clears canvas when real controls appear
    d._snap_cost = {42: 0.01}
    d.last = {42: {1: '1 window "Chrome"'}}
    tree = n("window", "Chrome", cls="Chrome_WidgetWin_1", children=[n("button", str(i)) for i in range(6)])
    d.reg = uia.Registry()
    d.reg.assign(42, flatten(tree))
    snap = {"trees": [tree], "flat": flatten(tree), "lines": d.reg.lines(flatten(tree)),
            "canvas": False, "hwnd": 42, "rect": (0, 0, 100, 100), "exe": "chrome.exe", "title": "Chrome"}

    def take(w, now=None):
        d.canvas[42] = False
        return snap
    d._take = take
    out2 = d.after_action(_clock=lambda: 100.6, _sleep=lambda s: None)
    assert d.is_canvas(42) is False and '+ ' in out2


def test_is_chat_matches_exe_or_window_title():
    from winhands.uia import is_chat
    assert is_chat("Discord.exe", "valorador | servidor - Discord")
    assert is_chat("chrome.exe", "(1) WhatsApp - Google Chrome")           # WhatsApp Web in a browser
    assert is_chat("ms-teams.exe", "") and is_chat("slack.exe", "") and is_chat("Signal.exe", "")
    assert is_chat("Telegram.exe", "") and is_chat("Messenger.exe", "")
    assert not is_chat("chrome.exe", "Cursos - Universidad Adolfo Ibáñez - Google Chrome")
    assert not is_chat("notepad.exe", "notes.txt")


def test_route_line_flags_target_foreground_mismatch():
    from winhands.uia import route_line
    t = {"title": "UAI Online", "hwnd": 1, "exe": "chrome.exe"}
    f = {"title": "Discord", "hwnd": 2, "exe": "Discord.exe"}
    assert "MISMATCH" in route_line(t, f) and "MISMATCH" in route_line(None, f)
    ok = route_line(t, t)
    assert "MISMATCH" not in ok and "hwnd=1" in ok and ok.startswith("input: target")


def test_route_note_only_after_real_input(monkeypatch):
    from winhands import uia
    d = object.__new__(uia.Desk)
    info = {"title": "W", "hwnd": 1, "exe": "x.exe"}
    d.target_info, d.foreground_info = lambda: info, lambda: info
    monkeypatch.setattr(uia.inputs, "last", [100.0])
    assert d.route_note(since=200.0) == ""                    # nothing was injected during this run
    assert d.route_note(since=50.0).startswith("input: target")


def _chat_desk(monkeypatch, exe, title, confirmed=False):
    from winhands import uia

    class W:
        NativeWindowHandle, Name, ProcessId = 7, title, 1
    w = W()
    monkeypatch.setattr(uia, "_exe", lambda pid: exe)
    d, sent = object.__new__(uia.Desk), []
    d.confirmed, d.win = confirmed, w
    d.resolve = lambda target=None: w
    d._front = lambda w=None: None
    d.foreground_info = lambda: {"title": title, "hwnd": 7, "exe": exe}
    monkeypatch.setattr(uia.inputs, "press", lambda spec, times=1, **k: sent.append(spec))
    monkeypatch.setattr(uia.inputs, "text", lambda s: sent.append(s))
    return d, sent


def test_enter_in_chat_app_needs_confirm(monkeypatch):
    import pytest
    from winhands import uia
    d, sent = _chat_desk(monkeypatch, "Discord.exe", "general - Discord")
    with pytest.raises(uia.GuardBlocked):
        d.type("hi", enter=True)
    for spec in ("enter", "ctrl+enter"):
        with pytest.raises(uia.GuardBlocked):
            d.key(spec)
    assert sent == []                                          # not even the text was typed
    d.type("draft")                                            # typing a draft is harmless
    d.key("ctrl+s")
    assert sent == ["draft", "ctrl+s"]


def test_enter_in_chat_app_allowed_when_confirmed_or_not_chat(monkeypatch):
    d, sent = _chat_desk(monkeypatch, "Discord.exe", "general - Discord", confirmed=True)
    d.type("hi", enter=True)
    assert sent == ["hi", "enter"]
    d, sent = _chat_desk(monkeypatch, "notepad.exe", "notes.txt")
    d.type("hi", enter=True)
    d.key("enter")
    assert sent == ["hi", "enter", "enter"]


def test_enter_in_whatsapp_web_tab_needs_confirm(monkeypatch):
    import pytest
    from winhands import uia
    d, _ = _chat_desk(monkeypatch, "chrome.exe", "(1) WhatsApp - Google Chrome")
    with pytest.raises(uia.GuardBlocked):
        d.key("enter")


def test_app_notes_when_window_could_not_be_brought_to_front(monkeypatch):
    from winhands import uia

    class Win:
        NativeWindowHandle, Name, ProcessId = 9, "Paint", 1

    def desk(front):
        d, calls = object.__new__(uia.Desk), []
        d._hwnds = lambda: [9] if calls else (calls.append(1) or [])
        d._ctrl = lambda h: Win()
        d._usable, d._guard, d.stop, d._spawn, d._front = (lambda w: True), (lambda w: None), (lambda: None), \
            (lambda cmd: None), front
        d.win = None
        return d
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia, "_title", lambda h: "Paint" if h == 9 else "")
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_exe", lambda pid: "mspaint.exe")

    def boom(w=None):
        raise RuntimeError("could not bring 'Paint' to front; input not sent")
    out = desk(boom).app("mspaint.exe")
    assert out.startswith("Paint") and "not brought to front" in out and "could not bring" in out
    assert desk(lambda w=None: None).app("mspaint.exe") == "Paint"


def test_focus_accepts_hwnd_and_title_keywords():
    from winhands import uia
    d, seen = object.__new__(uia.Desk), []

    class W:
        NativeWindowHandle, Name = 1, "Chrome"
    d.resolve = lambda target=None: (seen.append(target), W())[1]
    d._front = lambda w=None: None
    assert d.focus(5) == "Chrome"
    d.focus(hwnd=6)
    d.focus(title="Chrome")
    d.focus()
    assert seen == [5, 6, "Chrome", None]


class _Win:
    def __init__(self, h, name, cls=""):
        self.NativeWindowHandle, self.Name, self.ClassName, self.ProcessId = h, name, cls, 1


class _U32:
    """Fake user32: owner 1 (Chrome) is blocked by its modal file picker 2."""
    def __init__(self, fg=2, owner_enabled=False):
        self.fg, self.owner_enabled = fg, owner_enabled

    def GetAncestor(self, h, flag):
        return 1 if h in (1, 2) else h

    def GetForegroundWindow(self):
        return self.fg

    def IsWindowEnabled(self, h):
        return h != 1 or self.owner_enabled


def test_wins_lists_owned_dialogs_that_uia_nests_under_their_owner(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")
    created = []

    class Auto:
        def ControlFromHandle(self, h):
            created.append(h)
            return {1: owner, 2: picker}[h]
    d = object.__new__(uia.Desk)
    d.auto, d.hidden = Auto(), set()
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [2, 1])
    monkeypatch.setattr(uia, "_cloaked", lambda h: False)
    monkeypatch.setattr(uia, "_class", lambda h: {1: "Chrome_WidgetWin_1", 2: "#32770"}[h])
    monkeypatch.setattr(uia, "_modal", lambda h: h == 2)
    monkeypatch.setattr(uia, "_title", lambda h: {1: "Chrome", 2: "Abrir"}[h])
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_exe", lambda pid: "chrome.exe")
    assert d._wins() == {2: picker, 1: owner}
    assert d._wins() == {2: picker, 1: owner} and created == [2, 1]  # cached
    d.hidden = {2}
    assert d._wins() == {1: owner} and 2 not in d._wcache              # own overlay excluded & dead purged


def test_after_action_targets_a_new_file_picker_with_its_full_tree(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d.before, d.canvas, d.deny = owner, {1}, {}, []
    d._hwnds = lambda: [1, 2]
    d._ctrl = lambda h: {1: owner, 2: picker}[h]
    d._alive = lambda w: True
    d.reg = uia.Registry()
    tree = n("window", "Abrir", children=[n("edit", "Nombre de archivo")])
    d.reg.assign(2, flatten(tree))
    d._take = lambda w, now=None: {"trees": [tree], "flat": flatten(tree), "lines": d.reg.lines(flatten(tree)),
                                    "canvas": False, "hwnd": 2, "rect": (0, 0, 100, 100),
                                    "exe": "chrome.exe", "title": "Abrir"}
    monkeypatch.setattr(uia, "_u32", _U32())
    monkeypatch.setattr(uia, "_modal", lambda h: h == 2)
    out = d.after_action(acted=False)
    assert d.win is picker and 'window "Abrir"' in out and "Nombre de archivo" in out


def test_after_action_keeps_diffing_owned_menus(monkeypatch):
    from winhands import uia
    owner, menu = _Win(1, "Chrome"), _Win(2, "", "#32768")
    d = object.__new__(uia.Desk)
    d.win, d.before, d.canvas, d.last = owner, {1}, {}, {1: {1: '1 window "Chrome"'}}
    d._hwnds = lambda: [1, 2]
    d._alive = lambda w: True
    d.reg = uia.Registry()
    tree = n("window", "Chrome", children=[n("menu item", "Copy")])
    d.reg.assign(1, flatten(tree))
    d._take = lambda w, now=None: {"trees": [tree], "flat": flatten(tree), "lines": d.reg.lines(flatten(tree)),
                                    "canvas": False, "hwnd": 1, "rect": (0, 0, 100, 100),
                                    "exe": "chrome.exe", "title": "Chrome"}
    monkeypatch.setattr(uia, "_u32", _U32(fg=1, owner_enabled=True))
    monkeypatch.setattr(uia, "_modal", lambda h: False)
    out = d.after_action(acted=False)
    assert d.win is owner and '+ ' in out and 'menu item "Copy"' in out


def test_resolve_redirects_a_blocked_target_to_its_modal_dialog(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d.deny = owner, []
    d._alive = lambda w: True
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {1: owner, 2: picker}[h]})()
    monkeypatch.setattr(uia, "_dialog_of", lambda h: 2 if h == 1 else None)
    monkeypatch.setattr(uia, "_u32", _U32())
    assert d.resolve() is picker                       # the picker opened late: still found
    assert d.resolve(1) is picker                      # an explicit owner target is blocked too
    monkeypatch.setattr(uia, "_u32", _U32(owner_enabled=True))
    assert d.resolve() is owner                        # modeless dialogs (Find) never hijack


def test_foreground_info_reports_a_targeted_dialog_itself(monkeypatch):
    from winhands import uia
    picker = _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d._alive = picker, (lambda w: True)
    monkeypatch.setattr(uia, "_u32", _U32(fg=2))
    monkeypatch.setattr(uia, "_title", lambda h: {1: "Chrome", 2: "Abrir"}[h], raising=False)
    monkeypatch.setattr(uia, "_pid", lambda h: 1, raising=False)
    monkeypatch.setattr(uia, "_exe", lambda pid: "chrome.exe")
    info = d.foreground_info()
    assert info["hwnd"] == 2 and "MISMATCH" not in uia.route_line(d._info(picker), info)
    d.win = _Win(1, "Chrome")                       # targeting the owner: the dialog still counts as it
    assert d.foreground_info()["hwnd"] == 1


def test_resolve_rejects_element_id_with_clear_error():
    import pytest
    from winhands import uia
    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.reg.rec[181] = {"role": "list item", "name": "Q1", "hwnd": 1}
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: (_ for _ in ()).throw(OSError("bad hwnd"))})()
    with pytest.raises(LookupError, match="element id"):
        d.resolve(181)


def test_click_uses_toggle_and_selection_patterns_before_mouse(monkeypatch):
    from winhands import uia
    d, calls = object.__new__(uia.Desk), []
    d.stop, d.confirmed = (lambda: None), False
    d._id = lambda i, n, r: i
    d._checked = lambda i, need_rect=False: (
        {"name": "Opt", "role": "radio button" if i == 2 else "check box",
         "invoke": False, "checked": "off" if i == 1 else None, "selected": False if i == 2 else None, "el": i},
        {"rect": (0, 0, 10, 10)},
    )
    class Ctl:
        def GetTogglePattern(self):
            return type("P", (), {"Toggle": lambda s, waitTime=0: calls.append("toggle")})()
        def GetSelectionItemPattern(self):
            return type("P", (), {"Select": lambda s, waitTime=0: calls.append("select")})()
    d._ctl = lambda rec: Ctl()
    monkeypatch.setattr(uia.inputs, "click_at", lambda *a, **k: calls.append("mouse"))
    d.click(1)
    d.click(2)
    assert calls == ["toggle", "select"]



def test_hwnds_win32_filters_cloaked_hidden_shell_and_keeps_modal_menu_uwp(monkeypatch):
    from winhands import uia
    meta = {
        10: ("Chrome", "Chrome_WidgetWin_1", "chrome.exe", False, False),
        11: ("Hidden UWP", "ApplicationFrameWindow", "ApplicationFrameHost.exe", True, False),
        12: ("Calculator", "ApplicationFrameWindow", "ApplicationFrameHost.exe", False, False),
        13: ("", "#32770", "notepad.exe", False, True),
        14: ("", "#32768", "notepad.exe", False, False),
        15: ("Toast", "Windows.UI.Core.CoreWindow", "ShellExperienceHost.exe", False, False),
        16: ("", "DummyClass", "app.exe", False, False),
        17: ("Overlay", "OverlayWin", "python.exe", False, False),
    }
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [10, 11, 12, 13, 14, 15, 16, 17])
    monkeypatch.setattr(uia, "_cloaked", lambda h: meta[h][3])
    monkeypatch.setattr(uia, "_class", lambda h: meta[h][1])
    monkeypatch.setattr(uia, "_modal", lambda h: meta[h][4])
    monkeypatch.setattr(uia, "_title", lambda h: meta[h][0])
    monkeypatch.setattr(uia, "_pid", lambda h: h)
    monkeypatch.setattr(uia, "_exe", lambda pid: meta[pid][2])
    d = object.__new__(uia.Desk)
    d.hidden = {17}
    assert d._hwnds() == [10, 12, 13, 14]


def test_mark_windows_and_popups_avoid_unneeded_controls(monkeypatch):
    from winhands import uia
    created = []

    class Auto:
        def ControlFromHandle(self, h):
            created.append(h)
            return _Win(h, "", "#32768")

    class FakeU32:
        def GetAncestor(self, h, flag):
            return 1 if h == 3 else h
        def GetForegroundWindow(self):
            return 1
        def IsIconic(self, h):
            return False
        def IsZoomed(self, h):
            return h == 1

    d = object.__new__(uia.Desk)
    d.auto, d.hidden, d.acted = Auto(), set(), True
    d._hwnds = lambda: [1, 2, 3]
    d.mark()
    assert d.before == {1, 2, 3} and d.acted is False and created == []

    monkeypatch.setattr(uia, "_u32", FakeU32())
    monkeypatch.setattr(uia, "_modal", lambda h: False)
    monkeypatch.setattr(uia, "_title", lambda h: {1: "App", 2: "Other", 3: ""}[h])
    monkeypatch.setattr(uia, "_rect", lambda h: (0, 0, 100, 50))
    monkeypatch.setattr(uia, "_pid", lambda h: {1: 10, 2: 20, 3: 10}[h])
    monkeypatch.setattr(uia, "_exe", lambda pid: "app.exe")
    monkeypatch.setattr(uia, "_class", lambda h: "#32768" if h == 3 else "AppWnd")
    wlist = d.windows().splitlines()
    assert len(wlist) == 2 and "max foreground" in wlist[0] and created == []

    owner = _Win(1, "App")
    owner.ProcessId = 10
    pops = d._popups(owner)
    assert [p.NativeWindowHandle for p in pops] == [3] and created == [3]


def test_needs_wake_only_for_chromium_with_childless_render_or_document():
    from winhands import uia
    notepad = flatten(n("window", "Notes", cls="Notepad", children=[n("document", "Text")]))
    word = flatten(n("window", "Doc", cls="OpusApp", children=[n("document", "Body")]))
    term = flatten(n("window", "PS", cls="CASCADIA_HOSTING_WINDOW_CLASS", children=[n("document")]))
    assert not uia.needs_wake(notepad, "Notepad")
    assert not uia.needs_wake(word, "OpusApp")
    assert not uia.needs_wake(term, "CASCADIA_HOSTING_WINDOW_CLASS")
    assert not uia.needs_wake([], "Chrome_WidgetWin_1")

    chrome_doc = flatten(n("window", "Chrome", cls="Chrome_WidgetWin_1", children=[n("document")]))
    chrome_rwh = flatten(n("window", "App", cls="MyApp",
                           children=[n("pane", cls="Chrome_RenderWidgetHostHWND")]))
    chrome_ready = flatten(n("window", "Chrome", cls="Chrome_WidgetWin_1",
                             children=[n("pane", cls="Chrome_RenderWidgetHostHWND",
                                         children=[n("document", children=[n("button", "OK")])])]))
    assert uia.needs_wake(chrome_doc, "Chrome_WidgetWin_1")
    assert uia.needs_wake(chrome_rwh, "MyApp")
    assert not uia.needs_wake(chrome_ready, "Chrome_WidgetWin_1")


def test_after_action_settle_loop_and_staged_new_window(monkeypatch):
    from winhands import uia
    monkeypatch.setattr(uia, "_u32", _U32(fg=1, owner_enabled=True))
    t = [0.0]
    sleeps = []

    def clock():
        return t[0]

    def sleep(dt):
        sleeps.append(round(dt, 3))
        t[0] += dt

    d = object.__new__(uia.Desk)
    d.win = _Win(1, "App")
    d.before, d.canvas, d.deny = {1}, {}, []
    d.reg = uia.Registry()
    d._hwnds = lambda: [1]
    d._alive = lambda w: True

    def make_snap(hwnd, *names):
        tree = n("window", "App", rid=(1,), children=[n("button", nm, rid=(i + 2,)) for i, nm in enumerate(names)])
        flat = flatten(tree)
        d.reg.assign(hwnd, flat)
        return {"trees": [tree], "flat": flat, "lines": d.reg.lines(flat),
                "canvas": False, "hwnd": hwnd, "rect": (0, 0, 100, 100), "exe": "app.exe", "title": "App"}

    # 1. acted=False: zero sleeps
    d.last = {1: {1: '1 window "App"'}}
    snaps = [make_snap(1, "A")]
    d._take = lambda w, now=None: snaps.pop(0)
    out = d.after_action(acted=False, _clock=clock, _sleep=sleep)
    assert sleeps == [] and '+ ' in out

    # 2. acted=True with staged updates: base -> s1 -> s2 -> s2 (settled!)
    t[0] = 0.0
    sleeps.clear()
    base = make_snap(1, "Old")["lines"]
    d.last = {1: base}
    settled = make_snap(1, "Old", "Stage2")
    snaps = [make_snap(1, "Old"), make_snap(1, "Stage1"), settled, settled]
    d._take = lambda w, now=None: snaps.pop(0)
    out = d.after_action(acted=True, settle=1.0, _clock=clock, _sleep=sleep)
    assert sleeps == [0.05, 0.08, 0.08, 0.08]
    assert '+ ' in out and 'button "Stage2"' in out and 'Stage1' not in out
    assert d.last[1] == settled["lines"]

    # 3. acted=True with no change: stops after quiet_until (0.25s) rather than full settle (1.0s)
    t[0] = 0.0
    sleeps.clear()
    same = make_snap(1, "Same")
    d.last = {1: same["lines"]}
    d._take = lambda w, now=None: same
    out = d.after_action(acted=True, settle=1.0, _clock=clock, _sleep=sleep)
    assert out.endswith("(no change)") and 0.25 <= sum(sleeps) < 0.5

    # 4. settle=0: zero sleeps
    t[0] = 0.0
    sleeps.clear()
    d._take = lambda w, now=None: same
    d.after_action(acted=True, settle=0.0, _clock=clock, _sleep=sleep)
    assert sleeps == []

    # 5. New window loads in stages and settles before full tree is returned
    t[0] = 0.0
    sleeps.clear()
    d.before = {1}
    d._hwnds = lambda: [1, 3]
    d._ctrl = lambda h: _Win(3, "NewApp")
    monkeypatch.setattr(uia, "_modal", lambda h: False)
    new_snaps = [make_snap(3), make_snap(3, "Ready"), make_snap(3, "Ready")]
    d._take = lambda w, now=None: new_snaps.pop(0)
    out = d.after_action(acted=True, settle=1.0, _clock=clock, _sleep=sleep)
    assert d.win.NativeWindowHandle == 3 and 'Ready' in out and len(new_snaps) == 0


def test_desk_acted_target_hwnd_and_is_canvas_contract(monkeypatch):
    import pytest
    from winhands import uia
    d = object.__new__(uia.Desk)
    assert d.acted is False and d.target_hwnd() == 0 and d.is_canvas() is False

    class BadWin:
        @property
        def NativeWindowHandle(self):
            raise OSError("dead")
    d.win = BadWin()
    assert d.target_hwnd() == 0 and d.is_canvas() is False

    w = _Win(77, "Pad")
    d.win = w
    d._alive = lambda x: x is w
    d.canvas = {77: True, 88: False}
    assert d.target_hwnd() == 77 and d.is_canvas() is True and d.is_canvas(88) is False

    d._hwnds = lambda: [77]
    d.mark()
    assert d.acted is False

    # Helpers set acted=True; blocked guards leave acted=False
    d.stop, d.confirmed, d.deny = (lambda: None), False, []
    d._id = lambda i, n, r: 1
    d._checked = lambda i, need_rect=False: (
        {"name": "Delete", "role": "button", "settable": False},
        {"rect": (0, 0, 10, 10)},
    )
    with pytest.raises(uia.GuardBlocked):
        d.click(1)
    assert d.acted is False

    d.confirmed = True
    d._top_of = lambda rec: w
    d._front = lambda w=None: None
    d._ctl = lambda rec: type("C", (), {
        "GetInvokePattern": lambda s: type("P", (), {"Invoke": lambda s, waitTime=0: None})(),
        "GetValuePattern": lambda s: type("P", (), {"SetValue": lambda s, v, waitTime=0: None})(),
        "SetFocus": lambda s: None,
    })()
    monkeypatch.setattr(uia.inputs, "click_at", lambda *a, **k: None)
    monkeypatch.setattr(uia.inputs, "text", lambda s: None)
    monkeypatch.setattr(uia.inputs, "press", lambda *a, **k: None)
    monkeypatch.setattr(uia.inputs, "move", lambda *a, **k: None)
    monkeypatch.setattr(uia.inputs, "wheel", lambda *a, **k: None)
    d._checked = lambda i, need_rect=False: (
        {"name": "OK", "role": "button", "invoke": True, "settable": True, "hwnd": 77},
        {"rect": (0, 0, 10, 10)},
    )
    for call in (
        lambda: d.click(1),
        lambda: d.dclick(1),
        lambda: d.rclick(1),
        lambda: d.set_value(1, "x"),
        lambda: d.action(1, "focus"),
        lambda: d.type("x", id=1),
        lambda: d.key("ctrl+s"),
        lambda: d.scroll(1),
        lambda: (setattr(d, "resolve", lambda t=None: w), d.focus(77)),
    ):
        d.acted = False
        call()
        assert d.acted is True


def test_front_polls_and_falls_back_or_fails_closed(monkeypatch):
    import pytest
    from winhands import uia

    class FakeU32:
        def __init__(self, fg_seq, sfw_ok=True):
            self.fg_seq, self.sfw_ok = list(fg_seq), sfw_ok
            self.calls = []
        def GetForegroundWindow(self):
            return self.fg_seq.pop(0) if len(self.fg_seq) > 1 else self.fg_seq[0]
        def GetAncestor(self, h, flag):
            return h
        def IsIconic(self, h):
            return False
        def IsZoomed(self, h):
            return False
        def ShowWindow(self, h, cmd):
            self.calls.append(("show", cmd))
            return True
        def SetForegroundWindow(self, h):
            self.calls.append(("sfw", h))
            return self.sfw_ok

    d = object.__new__(uia.Desk)
    w = _Win(5, "App")
    sleeps = []
    t = [0.0]
    monkeypatch.setattr(uia.inputs, "touch", lambda: None)
    monkeypatch.setattr(uia.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: (sleeps.append(s), t.__setitem__(0, t[0] + s)))

    # Already foreground: no touch, no sleep
    u32 = FakeU32([5])
    monkeypatch.setattr(uia, "_u32", u32)
    d._front(w)
    assert u32.calls == [] and sleeps == []

    # Foreground after 2 polls (~20 ms): no minimize/restore
    u32 = FakeU32([9, 9, 5])
    monkeypatch.setattr(uia, "_u32", u32)
    d._front(w)
    assert ("show", 6) not in u32.calls and len(sleeps) == 1

    # Refused initially -> minimize/restore fallback succeeds
    sleeps.clear()
    t[0] = 0.0
    u32 = FakeU32([9, 9, 5], sfw_ok=False)
    monkeypatch.setattr(uia, "_u32", u32)
    d._front(w)
    assert ("show", 6) in u32.calls and ("show", 9) in u32.calls

    # Never becomes foreground: fails closed
    t[0] = 0.0
    u32 = FakeU32([9], sfw_ok=False)
    monkeypatch.setattr(uia, "_u32", u32)
    with pytest.raises(RuntimeError, match="input not sent"):
        d._front(w)


def test_wait_for_appears_gone_timeout_and_fast_key(monkeypatch):
    import pytest
    from winhands import uia
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    t, sleeps = [0.0], []
    monkeypatch.setattr(uia.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: (sleeps.append(s), t.__setitem__(0, t[0] + s)))

    seq = [[], [7]]
    d.find = lambda role=None, name=None, raw=False, fresh=False: seq.pop(0)
    assert d.wait_for("Save", timeout=1.0) == 7 and sleeps == [0.1]

    sleeps.clear()
    seq = [[7], []]
    assert d.wait_for("Loading", timeout=1.0, gone=True) is True and sleeps == [0.1]

    d.find = lambda **k: [7]
    with pytest.raises(TimeoutError, match="still present"):
        d.wait_for("Loading", timeout=0.2, gone=True)

    # Normal key() passes fast hold/gap to inputs.press
    got = []
    d.resolve = lambda target=None: _Win(1, "Notepad")
    d._front = lambda w=None: None
    monkeypatch.setattr(uia.inputs, "press", lambda spec, times=1, **kw: got.append((spec, times, kw)))
    d.key("ctrl+s", times=2)
    assert got == [("ctrl+s", 2, {"hold": 0.012, "gap": 0.012})]


def test_resolve_title_prefers_foreground_without_creating_extra_controls(monkeypatch):
    from winhands import uia
    created = []
    w1, w2 = _Win(10, "Doc - Chrome"), _Win(20, "Other - Chrome")
    d = object.__new__(uia.Desk)
    d.deny, d.hidden = [], set()
    d._hwnds = lambda: [20, 10]
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: (created.append(h), {10: w1, 20: w2}[h])[1]})()
    monkeypatch.setattr(uia, "_title", lambda h: {10: "Doc - Chrome", 20: "Other - Chrome"}[h])
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_exe", lambda pid: "chrome.exe")
    monkeypatch.setattr(uia, "_u32", _U32(fg=10, owner_enabled=True))
    monkeypatch.setattr(uia, "_dialog_of", lambda h: None)
    assert d.resolve("chrome") is w1 and created == [10]


def test_wait_window_polls_at_150ms_with_hwnds(monkeypatch):
    from winhands import uia
    w = _Win(11, "Calculator")
    created, sleeps, t = [], [], [0.0]
    seq = [[], [11]]
    d = object.__new__(uia.Desk)
    d.deny, d.stop = [], (lambda: None)
    d._hwnds = lambda: seq.pop(0)
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: (created.append(h), w)[1]})()
    monkeypatch.setattr(uia, "_title", lambda h: "Calculator")
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_exe", lambda pid: "ApplicationFrameHost.exe")
    monkeypatch.setattr(uia.time, "time", lambda: t[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: (sleeps.append(s), t.__setitem__(0, t[0] + s)))
    assert d.wait_window("calc", timeout=1.0) == "Calculator"
    assert sleeps == [0.15] and created == [11] and d.win is w


def test_text_editor_document_is_not_canvas_unless_chromium():
    from winhands import uia
    notepad = n("window", "notes.txt - Notepad", cls="Notepad", rect=(0, 0, 1000, 800), children=[
        n("menu bar", "Application", children=[n("menu item", "File"), n("menu item", "Edit")]),
        n("document", "Text editor", rect=(0, 60, 1000, 780), text_pattern=True),
    ])
    pruned = uia.prune(notepad, win_area=1000 * 800)[0]
    flat = flatten(pruned)
    doc = next(x for x in flat if x["role"] == "document")
    assert not doc.get("canvas")
    assert not uia.canvas_like(flat, (0, 0, 1000, 800))

    # Even without prune(), canvas_like treats a non-Chromium text_pattern document as non-canvas
    raw_notepad = flatten(n("window", "Notepad", cls="Notepad", rect=(0, 0, 100, 100),
                            children=[n("document", rect=(0, 0, 95, 95), text_pattern=True, canvas=True)]))
    assert not uia.canvas_like(raw_notepad, (0, 0, 100, 100))

    # In Chromium, a childless document (even with text_pattern) remains canvas
    chrome = n("window", "Edge", cls="Chrome_WidgetWin_1", rect=(0, 0, 100, 100),
               children=[n("button", str(i)) for i in range(6)]
               + [n("document", rect=(0, 10, 100, 100), text_pattern=True)])
    c_pruned = uia.prune(chrome, win_area=100 * 100)[0]
    c_flat = flatten(c_pruned)
    assert any(x.get("canvas") for x in c_flat)
    assert uia.canvas_like(c_flat, (0, 0, 100, 100))


def test_tree_skips_desktop_subtree_and_handles_comerror(monkeypatch):
    from winhands import uia

    class BoomEl:
        def BuildUpdatedCache(self, cr):
            raise uia._COMError(-2147467259, "timeout", (None, None, None, 0, None))

    d = object.__new__(uia.Desk)
    d.cr = object()
    monkeypatch.setattr(uia, "_class", lambda h: {1: "Progman", 2: "HungClass"}[h])
    monkeypatch.setattr(uia, "_rect", lambda h: (0, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_title", lambda h: {1: "Program Manager", 2: "Hung App"}[h])

    progman = _Win(1, "Program Manager", "Progman")
    progman.Element = type("E", (), {"BuildUpdatedCache": lambda *a: (_ for _ in ()).throw(AssertionError("walked"))})()
    t1 = d._tree(progman)
    assert t1["canvas"] is True and t1["children"] == []

    hung = _Win(2, "Hung App", "HungClass")
    hung.Element = BoomEl()
    t2 = d._tree(hung)
    assert t2["canvas"] is True and "UIA error" in t2["value"]


def test_guard_blocks_secret_env_titles_without_false_positives():
    import pytest
    from winhands import uia
    d = object.__new__(uia.Desk)
    d.deny = ["bitwarden"]
    for bad in (".env", ".env - Notepad", "*.env - Bloc de notas", ".env.local - VS Code",
                ".env.production.local", r"C:\repo\.env - Notepad++"):
        with pytest.raises(PermissionError):
            d._guard(_Win(1, bad))
    for ok in (".environment - Settings", "my.environment", "environment.py", "notes.txt"):
        d._guard(_Win(1, ok))


def test_type_verifies_setvalue_and_clicks_to_focus_on_contenteditable(monkeypatch):
    from winhands import uia

    class FakeVP:
        def __init__(self, initial, updates_on_poll=None):
            self.Value = initial
            self.updates_on_poll = updates_on_poll
            self.calls = 0

        def SetValue(self, v, waitTime=0):
            if self.updates_on_poll is None:
                self.Value = v

    class FakeCtl:
        def __init__(self, vp, has_focus=True):
            self.vp = vp
            self.HasKeyboardFocus = has_focus

        def GetValuePattern(self):
            return self.vp

        def SetFocus(self):
            pass

    # 1. Immediate SetValue success: 0 sleeps
    sleeps = []
    vp_fast = FakeVP("")
    assert uia.Desk._try_set_value(FakeCtl(vp_fast), "hola", _sleep=sleeps.append) is True
    assert vp_fast.Value == "hola" and sleeps == []

    # 2. Delayed SetValue (e.g. HTML <input>): polls until Value changes
    class DelayedVP(FakeVP):
        def __init__(self):
            super().__init__("")
            self.reads = 0

        @property
        def Value(self):
            self._reads = getattr(self, "_reads", 0) + 1
            return "hola" if self._reads >= 3 else ""

        @Value.setter
        def Value(self, v):
            pass

    vp_del = DelayedVP()
    sleeps.clear()
    assert uia.Desk._try_set_value(FakeCtl(vp_del), "hola", _sleep=sleeps.append) is True
    assert len(sleeps) >= 1

    # 3. Contenteditable ignores SetValue silently + SetFocus fails -> click center + keys
    d = object.__new__(uia.Desk)
    d.confirmed, d.deny = True, []
    d._top_of = lambda rec: _Win(1, "WhatsApp - Google Chrome")
    d._front = lambda w=None: None
    d._id = lambda i, n, r: 1
    d._checked = lambda i, need_rect=False: (
        {"name": "Escribir un mensaje", "role": "edit", "settable": True, "rect": (100, 200, 300, 240), "hwnd": 1},
        {"rect": (100, 200, 300, 240)},
    )
    vp_stuck = FakeVP("\n", updates_on_poll=False)
    d._ctl = lambda rec: FakeCtl(vp_stuck, has_focus=False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    events = []
    monkeypatch.setattr(uia.inputs, "click_at", lambda x, y: events.append(("click_at", x, y)))
    monkeypatch.setattr(uia.inputs, "text", lambda s: events.append(("text", s)))
    monkeypatch.setattr(uia.inputs, "press", lambda k: events.append(("press", k)))

    d.type("hola", name="Escribir un mensaje", role="edit", enter=True)
    assert events == [("click_at", 200, 220), ("text", "hola"), ("press", "enter")]

    # 4. If SetFocus succeeds (HasKeyboardFocus=True), skip click_at
    events.clear()
    d._ctl = lambda rec: FakeCtl(vp_stuck, has_focus=True)
    d.type("hola", name="Escribir un mensaje", role="edit", enter=False)
    assert events == [("text", "hola")]


def test_keep_behind_foreground_places_target_behind_user_fg(monkeypatch):
    from winhands import uia
    calls = []

    class FakeU32:
        def __init__(self, fg=5, valid=(5, 9)):
            self.fg, self.valid = fg, set(valid)

        def GetForegroundWindow(self):
            return self.fg

        def IsWindow(self, h):
            return h in self.valid

        def SetWindowPos(self, h, after, x, y, cx, cy, flags):
            calls.append((h, after, x, y, cx, cy, flags))
            return True

    monkeypatch.setattr(uia, "_u32", FakeU32(fg=5, valid=(5, 9)))
    assert uia._keep_behind_foreground(9) is True
    assert calls == [(9, uia.HWND_BOTTOM, 0, 0, 0, 0, uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_NOACTIVATE)]

    calls.clear()
    assert uia._keep_behind_foreground(5) is False
    assert uia._keep_behind_foreground(9, user_fg=99) is False
    assert uia._keep_behind_foreground(99, user_fg=5) is False
    assert calls == []


def test_spawn_background_uses_noactivate_wmi_and_popen_fallback(monkeypatch):
    import types
    import pytest
    from winhands import input_policy, uia

    # 1. WMI Win32_ProcessStartup with ShowWindow = 4 (SW_SHOWNOACTIVATE)
    recorded = {}

    class FakeStartup:
        ShowWindow = None

    class FakeInParams:
        CommandLine = None
        ProcessStartupInformation = None

    class FakeWmi:
        def Get(self, cls):
            if cls == "Win32_ProcessStartup":
                return types.SimpleNamespace(SpawnInstance_=lambda: recorded.setdefault("startup", FakeStartup()))
            return types.SimpleNamespace(Methods_=lambda name: types.SimpleNamespace(
                InParameters=types.SimpleNamespace(SpawnInstance_=lambda: recorded.setdefault("inp", FakeInParams()))
            ))

        def ExecMethod(self, cls, meth, inp):
            recorded["exec"] = (cls, meth, inp.CommandLine, inp.ProcessStartupInformation.ShowWindow)
            return types.SimpleNamespace(ReturnValue=0)

    fake_client = types.SimpleNamespace(GetObject=lambda uri: FakeWmi())
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=fake_client))
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    monkeypatch.setattr(uia.subprocess, "Popen", lambda *a, **k: pytest.fail("Popen should not run when WMI succeeds"))
    uia.Desk._spawn_background("notepad.exe")
    assert recorded["exec"] == ("Win32_Process", "Create", "notepad.exe", 4)

    # 2. Fallback to subprocess.Popen with STARTF_USESHOWWINDOW + wShowWindow = 4
    popen_calls = []
    bad_client = types.SimpleNamespace(GetObject=lambda uri: (_ for _ in ()).throw(RuntimeError("no wmi")))
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=bad_client))
    monkeypatch.setitem(sys.modules, "win32com.client", bad_client)
    monkeypatch.setattr(uia.subprocess, "Popen", lambda cmd, **kw: popen_calls.append((cmd, kw)))
    uia.Desk._spawn_background("calc.exe")
    assert len(popen_calls) == 1
    si = popen_calls[0][1]["startupinfo"]
    assert popen_calls[0][0] == "calc.exe"
    assert (si.dwFlags & uia.subprocess.STARTF_USESHOWWINDOW) and si.wShowWindow == 4

    # 3. Disarmed fails closed
    input_policy._disarm()
    try:
        with pytest.raises(input_policy.BackgroundBlockedError):
            uia.Desk._spawn_background("notepad.exe")
    finally:
        input_policy._enter_normal()


def test_app_background_mode_never_fronts_keeps_behind_restores_fg_and_activates(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import background_mode, input_policy, uia

    class FakeU32:
        def __init__(self, fg_seq, valid=(5, 9, 12)):
            self.fg_seq, self.valid = list(fg_seq), set(valid)
            self.swp, self.sfw = [], []

        def GetForegroundWindow(self):
            return self.fg_seq.pop(0) if len(self.fg_seq) > 1 else self.fg_seq[0]

        def IsWindow(self, h):
            return h in self.valid

        def SetWindowPos(self, h, after, x, y, cx, cy, flags):
            self.swp.append((h, after, flags))
            return True

        def SetForegroundWindow(self, h):
            self.sfw.append(h)
            return False  # even if Windows denies SetForegroundWindow, must be best-effort

    def make_desk(seq, win_obj):
        d = object.__new__(uia.Desk)
        d.deny, d.hidden, d.stop = [], set(), (lambda: None)
        d._usable = lambda w: True
        d._front = lambda w=None: pytest.fail("_front must never be called in background")
        d._ctrl = lambda h: win_obj
        hwnd_seq = list(seq)
        d._hwnds = lambda: hwnd_seq.pop(0) if len(hwnd_seq) > 1 else hwnd_seq[0]
        return d

    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia, "_title", lambda h: {9: "Untitled - Notepad", 12: "Calculator"}.get(h, ""))
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_exe", lambda pid: "app.exe")

    # 1. Normal mode + background=True: uses _spawn_background, keeps behind user_fg=5, restores 5 when launch steals fg=9, enters background
    u32 = FakeU32([5, 9])  # before launch fg=5, after launch fg jumped to 9
    monkeypatch.setattr(uia, "_u32", u32)
    events = []
    monkeypatch.setattr(uia.Desk, "_spawn_background", staticmethod(lambda arg: events.append(("spawn_bg", arg))))
    monkeypatch.setattr(background_mode, "input_mode", lambda m, targets=None: (events.append(("input_mode", m, targets)), input_policy._enter_background())[1])
    w9 = _Win(9, "Untitled - Notepad")
    d = make_desk([[], [9]], w9)
    try:
        out = d.app("notepad.exe", background=True)
        assert out == "Untitled - Notepad" and d.win is w9 and d.before == {9}
        assert events == [("spawn_bg", "notepad.exe"), ("input_mode", "background", [9])]
        assert u32.swp == [(9, uia.HWND_BOTTOM, uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_NOACTIVATE)]
        assert u32.sfw == [5]
    finally:
        input_policy._enter_normal()

    # 2. Already in background mode + mocked 1-arg _spawn: auto-detects bg=True and calls adopt_target
    u32 = FakeU32([5, 5])
    monkeypatch.setattr(uia, "_u32", u32)
    events.clear()
    monkeypatch.setattr(background_mode, "_state", {**background_mode._state, "sessions": {"9": SimpleNamespace(state="ACTIVE")}, "current": "9"})
    monkeypatch.setattr(background_mode, "adopt_target", lambda h: events.append(("adopt", h)))
    input_policy._enter_background()
    try:
        w12 = _Win(12, "Calculator")
        d2 = make_desk([[9], [9, 12]], w12)
        d2._spawn = lambda cmd: events.append(("mock_spawn", cmd))
        assert d2.app("calc.exe") == "Calculator"
        assert events == [("mock_spawn", "calc.exe"), ("adopt", 12)]
        assert u32.swp == [(12, uia.HWND_BOTTOM, uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_NOACTIVATE)]
        assert u32.sfw == []
        with pytest.raises(input_policy.BackgroundBlockedError):
            d2.app("calc.exe", background=False)
    finally:
        input_policy._enter_normal()

    # 3. Disarmed fails closed for background=True and background=None
    input_policy._disarm()
    try:
        with pytest.raises(input_policy.BackgroundBlockedError):
            d.app("notepad.exe", background=True)
        with pytest.raises(input_policy.BackgroundBlockedError):
            d.app("notepad.exe")
    finally:
        input_policy._enter_normal()


def test_background_helper_focus_windows_and_wait_window(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import background_mode, input_policy, uia

    class FakeU32:
        def __init__(self, fg_seq, valid=(5, 9, 12)):
            self.fg_seq, self.valid = list(fg_seq), set(valid)
            self.swp, self.sfw = [], []

        def GetForegroundWindow(self):
            return self.fg_seq.pop(0) if len(self.fg_seq) > 1 else self.fg_seq[0]

        def IsWindow(self, h):
            return h in self.valid

        def IsIconic(self, h):
            return False

        def IsZoomed(self, h):
            return False

        def SetWindowPos(self, h, after, x, y, cx, cy, flags):
            self.swp.append((h, after, flags))
            return True

        def SetForegroundWindow(self, h):
            self.sfw.append(h)
            return True

    w9, w12 = _Win(9, "Untitled - Notepad"), _Win(12, "Calculator")
    d = object.__new__(uia.Desk)
    d.deny, d.hidden, d.stop = [], set(), (lambda: None)
    d._usable = lambda w: True
    d._front = lambda w=None: pytest.fail("_front must never be called")
    d._ctrl = lambda h: {9: w9, 12: w12}.get(h)
    d._hwnds = lambda: [9, 12]
    d.resolve = lambda target=None: w9 if target in ("Notepad", 9, None) else (_ for _ in ()).throw(LookupError("not found"))
    monkeypatch.setattr(uia, "_title", lambda h: {9: "Untitled - Notepad", 12: "Calculator"}.get(h, ""))
    monkeypatch.setattr(uia, "_pid", lambda h: h)
    monkeypatch.setattr(uia, "_exe", lambda pid: {9: "notepad.exe", 12: "calc.exe"}.get(pid, "?"))
    monkeypatch.setattr(uia, "_rect", lambda h: (0, 0, 100, 100))

    # 1. background("Notepad") in normal mode activates background without _front and keeps behind user_fg=5
    u32 = FakeU32([5])
    monkeypatch.setattr(uia, "_u32", u32)
    calls = []
    monkeypatch.setattr(background_mode, "input_mode", lambda m, targets=None: (calls.append(("input_mode", m, targets)), input_policy._enter_background())[1])
    monkeypatch.setattr(background_mode, "input_status", lambda: {"mode": "background", "target": "9"})
    monkeypatch.setattr(background_mode, "input_target", lambda h: calls.append(("input_target", str(h))))
    monkeypatch.setattr(background_mode, "adopt_target", lambda h: calls.append(("adopt", h)))
    try:
        assert d.background("Notepad") == "Untitled - Notepad"
        assert d.win is w9 and calls == [("input_mode", "background", [9])]
        assert u32.swp == [(9, uia.HWND_BOTTOM, uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_NOACTIVATE)]

        # 2. background(cmd=...) delegates to app(..., background=True)
        seen_app = []
        monkeypatch.setattr(d, "app", lambda cmd, title=None, timeout=15.0, background=None: seen_app.append((cmd, title, timeout, background)) or "Calculator")
        assert d.background(cmd="calc.exe", title="Calculator", timeout=7.0) == "Calculator"
        assert seen_app == [("calc.exe", "Calculator", 7.0, True)]

        # 3. background() with no args in active background mode returns input_status()
        s9 = SimpleNamespace(identity=SimpleNamespace(target_hwnd="9"), state="ACTIVE")
        monkeypatch.setattr(background_mode, "_state", {**background_mode._state, "sessions": {"9": s9}, "current": "9"})
        assert d.background() == {"mode": "background", "target": "9"}

        # 4. windows() works in active background mode (without reg)
        monkeypatch.setattr(uia, "_u32", FakeU32([999]))
        win_text = d.windows()
        assert 'hwnd=9 "Untitled - Notepad" exe=notepad.exe' in win_text and "pinned" in win_text
        assert 'hwnd=12 "Calculator" exe=calc.exe' in win_text

        # 5. focus() in background mode never calls _front; switches authorized or adopts new
        assert d.focus() == "Untitled - Notepad"
        assert d.focus(9) == "Untitled - Notepad"
        assert ("input_target", "9") in calls
        assert d.focus(title="Calculator") == "Calculator"
        assert ("adopt", 12) in calls and d.win is w12
        assert d.acted is False

        # 6. wait_window() in background mode waits, keeps behind user_fg, restores fg if stolen, calls adopt_target
        u32 = FakeU32([5, 12])
        monkeypatch.setattr(uia, "_u32", u32)
        monkeypatch.setattr(uia.time, "sleep", lambda s: None)
        seq = [[9], [9, 12]]
        d._hwnds = lambda: seq.pop(0) if seq else [9, 12]
        assert d.wait_window(title="Calc", exe="calc.exe", timeout=1.0) == "Calculator"
        assert calls[-1] == ("adopt", 12) and d.win is w12
        assert u32.swp == [(12, uia.HWND_BOTTOM, uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_NOACTIVATE)]
        assert u32.sfw == [5]
    finally:
        input_policy._enter_normal()

    # 7. Disarmed blocks windows(), wait_window(), background(), focus()
    input_policy._disarm()
    try:
        for fn in (d.windows, lambda: d.wait_window("Calc"), lambda: d.background("Notepad"), lambda: d.focus("Notepad")):
            with pytest.raises(input_policy.BackgroundBlockedError):
                fn()
    finally:
        input_policy._enter_normal()


def test_background_type_clicks_before_setvalue_when_enter_true(monkeypatch):
    from types import SimpleNamespace
    from winhands import background_actions, background_mode, input_policy, uia

    events = []
    session = SimpleNamespace(identity=SimpleNamespace(target_hwnd='77', target_pid=1, start_ticks='1', session='s' * 32), state='ACTIVE')
    monkeypatch.setattr(background_mode, '_state', {**background_mode._state, 'sessions': {'77': session}, 'current': '77', 'pins': {'77': 'p'}, 'needs_observation': set()})
    monkeypatch.setattr(background_actions, '_validate', lambda s: None)
    monkeypatch.setattr(background_actions, '_ready', lambda s: None)
    monkeypatch.setattr(uia, '_title', lambda h: 'Google Chrome')
    monkeypatch.setattr(uia, '_exe', lambda p: 'chrome.exe')
    monkeypatch.setattr(uia.inputs, 'click_at', lambda x, y: events.append(('click_at', x, y)))
    monkeypatch.setattr(uia.inputs, 'text', lambda s: events.append(('text', s)))
    monkeypatch.setattr(uia.inputs, 'press', lambda k: events.append(('press', k)))

    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.confirmed, d.deny = True, []
    d._id = lambda i, n, r: 1
    d._checked = lambda i, need_rect=False: (
        {'name': 'Address and search bar', 'role': 'edit', 'settable': True, 'hwnd': 77},
        {'rect': (100, 40, 500, 70)},
    )
    d._ctl = lambda rec: 'ctl'

    input_policy._enter_background()
    try:
        # 1. settable + enter=True + SetValue succeeds -> _try_set_value first, then click_at to restore Chromium/field focus before press('enter')
        monkeypatch.setattr(d, '_try_set_value', lambda ctl, text: events.append(('set_value', text)) or True)
        d.type('https://example.com', id=1, enter=True)
        assert events == [('set_value', 'https://example.com'), ('click_at', 300, 55), ('press', 'enter')]

        # 2. settable + enter=False + SetValue succeeds -> NO click_at
        events.clear()
        d.type('draft', id=1, enter=False)
        assert events == [('set_value', 'draft')]

        # 3. settable + enter=True + SetValue fails -> single click_at, then text, then press('enter')
        events.clear()
        monkeypatch.setattr(d, '_try_set_value', lambda ctl, text: events.append(('set_value_fail', text)) or False)
        d.type('fallback', id=1, enter=True)
        assert events == [('set_value_fail', 'fallback'), ('click_at', 300, 55), ('text', 'fallback'), ('press', 'enter')]
    finally:
        input_policy._enter_normal()


def test_background_launch_cmd_uses_user_profile_with_new_window(tmp_path):
    from winhands import uia

    assert uia._background_launch_cmd('chrome.exe', home=tmp_path) == 'chrome.exe --new-window'
    assert uia._background_launch_cmd('"C:\\Program Files\\Google\\Chrome\\Application\\CHROME.EXE" https://example.com', home=tmp_path) == (
        '"C:\\Program Files\\Google\\Chrome\\Application\\CHROME.EXE" --new-window https://example.com'
    )
    assert uia._background_launch_cmd('msedge https://contoso.com', home=tmp_path) == 'msedge --new-window https://contoso.com'
    assert uia._background_launch_cmd('brave.exe https://example.com', home=tmp_path) == 'brave.exe --new-window https://example.com'
    assert uia._background_launch_cmd('chrome.exe --new-window https://example.com', home=tmp_path) == 'chrome.exe --new-window https://example.com'
    assert '--user-data-dir' not in uia._background_launch_cmd('chrome.exe https://example.com', home=tmp_path)
    custom = 'chrome.exe --user-data-dir="C:\\custom" https://example.com'
    assert uia._background_launch_cmd(custom, home=tmp_path) == 'chrome.exe --new-window --user-data-dir="C:\\custom" https://example.com'
    assert uia._background_launch_cmd('notepad.exe notes.txt', home=tmp_path) == 'notepad.exe notes.txt'
    assert uia._background_launch_cmd('calc.exe', home=tmp_path) == 'calc.exe'


def test_background_idle_authorizes_first_window_and_hooks_prevent_flash(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import background_actions, background_mode, input_policy, uia

    hook_events = []
    sleeps = []

    class FakeU32:
        def __init__(self, fg=5, valid=(5, 9, 12)):
            self.fg, self.valid = fg, set(valid)
            self.swp, self.sfw = [], []
            self.hooks = {}
            self.next_hk = 100

        def GetForegroundWindow(self):
            return self.fg

        def IsWindow(self, h):
            return h in self.valid

        def IsIconic(self, h):
            return False

        def IsZoomed(self, h):
            return False

        def GetAncestor(self, h, flag):
            return h

        def SetWindowPos(self, h, after, x, y, cx, cy, flags):
            self.swp.append((h, after, flags))
            return True

        def SetForegroundWindow(self, h):
            self.sfw.append(h)
            self.fg = h
            return True

        def SetWinEventHook(self, ev_min, ev_max, hmod, cb, pid, tid, flags):
            hk = self.next_hk
            self.next_hk += 1
            self.hooks[hk] = (ev_min, cb)
            hook_events.append(('hook', ev_min))
            return hk

        def PeekMessageW(self, msg, hwnd, mn, mx, rem):
            # Simulate EVENT_SYSTEM_FOREGROUND (0x0003) stealing fg to 9 during poll
            for ev, cb in list(self.hooks.values()):
                if ev == 0x0003 and self.fg == 5:
                    self.fg = 9
                    cb(0, 0x0003, 9, 0, 0, 0, 0)
            return 0

        def UnhookWinEvent(self, hk):
            hook_events.append(('unhook', hk))
            self.hooks.pop(hk, None)
            return True

    u32 = FakeU32()
    monkeypatch.setattr(uia, '_u32', u32)
    monkeypatch.setattr(uia.time, 'sleep', lambda s: sleeps.append(s))
    monkeypatch.setattr(uia, '_title', lambda h: {9: 'New Tab - Google Chrome', 12: 'Calculator'}.get(h, ''))
    monkeypatch.setattr(uia, '_pid', lambda h: h)
    monkeypatch.setattr(uia, '_exe', lambda pid: {9: 'chrome.exe', 12: 'calc.exe'}.get(pid, '?'))
    monkeypatch.setattr(uia, '_rect', lambda h: (0, 0, 100, 100))

    w9, w12 = _Win(9, 'New Tab - Google Chrome'), _Win(12, 'Calculator')
    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.deny, d.hidden, d.stop = [], set(), (lambda: None)
    d._usable = lambda w: True
    d._front = lambda w=None: pytest.fail('_front must never be called')
    d._ctrl = lambda h: {9: w9, 12: w12}.get(h)
    seq = [[], [], [9]]
    d._hwnds = lambda: seq.pop(0) if seq else [9, 12]
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: {9: w9, 12: w12}.get(h))

    calls = []
    monkeypatch.setattr(uia.Desk, '_spawn_background', staticmethod(lambda arg: calls.append(('spawn', arg))))
    monkeypatch.setattr(background_mode, '_state', {**background_mode._state, 'sessions': {}, 'current': None, 'pins': {}, 'problem': None, 'leftover': None})

    def fake_input_mode(mode_name, targets=None):
        calls.append(('input_mode', mode_name, targets))
        if mode_name == 'normal':
            background_mode._state['sessions'] = {}
            background_mode._state['current'] = None
            input_policy._enter_normal()
            return {'mode': 'background-idle'}
        h = str(targets[0])
        s = SimpleNamespace(identity=SimpleNamespace(target_hwnd=h, target_pid=int(h), start_ticks='1', session='a' * 32), state='ACTIVE')
        background_mode._state['sessions'] = {h: s}
        background_mode._state['current'] = h
        input_policy._enter_background()
        return {'mode': 'background', 'target': h}

    monkeypatch.setattr(background_mode, 'input_mode', fake_input_mode)
    monkeypatch.setattr(background_mode, 'adopt_target', lambda h: calls.append(('adopt', h)))
    monkeypatch.setattr(background_actions, '_validate', lambda s: None)

    input_policy.lock_background_only()
    try:
        # 1. background-idle -> app() launches Chrome with user's own profile (--new-window, no --user-data-dir), uses 0.02s poll + WinEventHook
        assert d.windows() == ''
        out = d.app('chrome.exe https://example.com')
        assert out == 'New Tab - Google Chrome'
        assert sleeps == [0.01]
        assert calls[0][0] == 'spawn' and '--new-window' in calls[0][1] and '--user-data-dir' not in calls[0][1]
        assert calls[1] == ('input_mode', 'background', [9])
        assert ('hook', uia.EVENT_OBJECT_SHOW) in hook_events and ('hook', uia.EVENT_SYSTEM_FOREGROUND) in hook_events
        assert len([e for e in hook_events if e[0] == 'unhook']) == 2
        assert (9, uia.HWND_BOTTOM, uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_NOACTIVATE) in u32.swp
        assert 5 in u32.sfw

        # 2. background-idle -> focus("Calculator") authorizes first window via input_mode
        background_mode._state['sessions'] = {}
        background_mode._state['current'] = None
        calls.clear()
        assert d.focus('Calculator') == 'Calculator'
        assert calls == [('input_mode', 'background', [12])]

        # 3. background-idle -> observe("Chrome") auto-engages background mode and snapshots tree
        background_mode._state['sessions'] = {}
        background_mode._state['current'] = None
        calls.clear()
        tree = n('window', 'New Tab - Google Chrome', rid=(1,), children=[n('button', 'OK', rid=(2,))])
        d.reg.assign(9, flatten(tree))
        d._take = lambda w, now=None: {
            'trees': [tree], 'flat': flatten(tree), 'lines': d.reg.lines(flatten(tree)),
            'canvas': False, 'hwnd': w.NativeWindowHandle, 'rect': (0, 0, 100, 100), 'exe': 'chrome.exe', 'title': w.Name,
        }
        obs = d.observe('Chrome')
        assert obs['hwnd'] == 9 and calls == [('input_mode', 'background', [9])]

        # 3b. active background mode -> observe("Calculator") auto-engages adopt_target(12)
        calls.clear()
        tree12 = n('window', 'Calculator', rid=(3,))
        d.reg.assign(12, flatten(tree12))
        d._take = lambda w, now=None: {
            'trees': [tree12], 'flat': flatten(tree12), 'lines': d.reg.lines(flatten(tree12)),
            'canvas': False, 'hwnd': w.NativeWindowHandle, 'rect': (0, 0, 100, 100), 'exe': 'calc.exe', 'title': w.Name,
        }
        monkeypatch.setattr(background_mode, 'adopt_target', lambda h: (
            calls.append(('adopt', h)),
            background_mode._state['sessions'].__setitem__(str(h), SimpleNamespace(identity=SimpleNamespace(target_hwnd=str(h), target_pid=h, start_ticks='1', session='b' * 32), state='ACTIVE')),
            background_mode._state.__setitem__('current', str(h)),
        ))
        obs2 = d.observe('Calculator')
        assert obs2['hwnd'] == 12 and calls == [('adopt', 12)]

        # 4. Recoverable disarmed in background_only recovers cleanly on app() / background()
        background_mode._state['sessions'] = {}
        background_mode._state['current'] = None
        input_policy._disarm()
        calls.clear()
        assert d.background('Calculator') == 'Calculator'
        assert ('input_mode', 'normal', None) in calls and ('input_mode', 'background', [12]) in calls

        # 5. Kill-switch disarmed stays blocked even in background_only
        input_policy._disarm()
        background_mode._state['problem'] = 'Killed: stopped by Ctrl+Alt+Q'
        with pytest.raises(input_policy.BackgroundBlockedError):
            d.app('notepad.exe')
    finally:
        background_mode._state['problem'] = None
        input_policy._unlock_for_tests()
        input_policy._enter_normal()


def test_resolve_launch_cmd_uses_app_paths(monkeypatch, tmp_path):
    import sys, types
    from winhands import uia

    chrome_exe = tmp_path / "chrome.exe"
    chrome_exe.write_text("", encoding="utf-8")

    class FakeKey:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER=1,
        HKEY_LOCAL_MACHINE=2,
        OpenKey=lambda root, subkey: FakeKey() if (root == 2 and subkey == r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") else (_ for _ in ()).throw(OSError("missing")),
        QueryValueEx=lambda key, name: (str(chrome_exe), 1),
    )
    monkeypatch.setattr(uia.shutil, "which", lambda exe: None)
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    cmd = 'chrome.exe --new-window --user-data-dir="C:\\profile" about:blank'
    assert uia._resolve_launch_cmd(cmd) == f'"{chrome_exe}" --new-window --user-data-dir="C:\\profile" about:blank'
    assert uia._resolve_launch_cmd('"C:\\Already\\Quoted.exe" --flag') == '"C:\\Already\\Quoted.exe" --flag'


def test_bg_launch_hooks_cloaks_and_uncloaks_in_finally(monkeypatch):
    import ctypes
    import pytest
    from winhands import uia

    cloak_calls = []

    class FakeDwm:
        def DwmSetWindowAttribute(self, h, attr, ptr, sz):
            val = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_int)).contents.value
            cloak_calls.append((int(getattr(h, "value", h)), attr, val))
            return 0

    class FakeU32:
        def __init__(self):
            self.hooks = {}
            self.next_hk = 1
            self.fg = 5
            self.swp = []

        def GetForegroundWindow(self):
            return self.fg

        def IsWindow(self, h):
            return h in (5, 9)

        def GetAncestor(self, h, flag):
            return h

        def SetWindowPos(self, h, after, x, y, cx, cy, flags):
            self.swp.append((h, after))
            return True

        def SetForegroundWindow(self, h):
            self.fg = h
            return True

        def SetWinEventHook(self, ev_min, ev_max, hmod, cb, pid, tid, flags):
            hk = self.next_hk
            self.next_hk += 1
            self.hooks[hk] = (ev_min, cb)
            return hk

        def PeekMessageW(self, msg, hwnd, mn, mx, rem):
            for ev, cb in list(self.hooks.values()):
                if ev == uia.EVENT_OBJECT_SHOW:
                    cb(0, uia.EVENT_OBJECT_SHOW, 9, 0, 0, 0, 0)
            return 0

        def UnhookWinEvent(self, hk):
            self.hooks.pop(hk, None)
            return True

    u32 = FakeU32()
    monkeypatch.setattr(uia, "_u32", u32)
    monkeypatch.setattr(uia, "_dwm", FakeDwm())
    monkeypatch.setattr(uia, "_launch_cloaked", set())

    with pytest.raises(RuntimeError, match="boom"):
        with uia._bg_launch_hooks({5}, 5) as pump:
            pump()
            assert 9 in uia._launch_cloaked
            assert cloak_calls == [(9, 13, 1)]
            raise RuntimeError("boom")

    assert 9 not in uia._launch_cloaked
    assert cloak_calls == [(9, 13, 1), (9, 13, 0)]
    assert (9, uia.HWND_BOTTOM) in u32.swp


def test_cmd_exe_name_and_app_never_hijacks_warp_on_title_change(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import background_mode, input_policy, uia

    assert uia._cmd_exe_name("chrome.exe https://web.whatsapp.com") == "chrome.exe"
    assert uia._cmd_exe_name(r'"C:\Program Files\Microsoft\Edge\Application\msedge.exe" --new') == "msedge.exe"
    assert uia._cmd_exe_name("notepad") == "notepad.exe"
    assert uia._cmd_exe_name("calc.exe") == "calc.exe"
    assert uia._cmd_exe_name("shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App") is None
    assert uia._cmd_exe_name("cmd.exe /c start notepad.exe") is None
    assert uia._cmd_exe_name("powershell -NoProfile -Command calc") is None

    titles = {5: "Warp - Tab 1", 9: "New Tab - Google Chrome"}
    exes = {5: "warp.exe", 9: "chrome.exe"}
    monkeypatch.setattr(uia, "_title", lambda h: titles.get(h, ""))
    monkeypatch.setattr(uia, "_pid", lambda h: h)
    monkeypatch.setattr(uia, "_exe", lambda pid: exes.get(pid, "?"))
    monkeypatch.setattr(uia, "_fg", lambda api=None: 5)
    monkeypatch.setattr(uia, "_restore_bg_zorder", lambda h, fg0: None)
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 5, IsWindow=lambda h: True))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    w_warp, w_chrome = _Win(5, "Warp - Tab 2"), _Win(9, "New Tab - Google Chrome")
    d = object.__new__(uia.Desk)
    d.deny, d.hidden, d.stop = [], set(), (lambda: None)
    d._usable = lambda w: True
    d._ctrl = lambda h: {5: w_warp, 9: w_chrome}.get(h)
    d._spawn_background = lambda arg: None
    monkeypatch.setattr(background_mode, "input_mode", lambda *a, **k: input_policy._enter_background())

    # Case 1: Warp already open changes title while Chrome launches -> never hijacks Warp, times out if Chrome doesn't open
    def hwnds_only_warp():
        titles[5] = "Warp - Tab 2 (updated)"
        return [5]

    d._hwnds = hwnds_only_warp
    titles[5] = "Warp - Tab 1"
    with pytest.raises(TimeoutError):
        d.app("chrome.exe https://example.com", timeout=0.05, background=True)

    # Case 2: Warp changes title AND Chrome appears on second poll -> selects Chrome, ignoring Warp
    seq = [[5], [5, 9]]

    def hwnds_warp_then_chrome():
        titles[5] = "Warp - Tab 3"
        return seq.pop(0) if seq else [5, 9]

    d._hwnds = hwnds_warp_then_chrome
    titles[5] = "Warp - Tab 1"
    try:
        assert d.app("chrome.exe https://example.com", timeout=0.5, background=True) == "New Tab - Google Chrome"
        assert d.win is w_chrome
    finally:
        input_policy._enter_normal()

    # Case 3: Existing user Chrome window changes title while new Chrome window launches with --new-window -> never hijacks user's existing Chrome window
    w_existing_chrome = _Win(8, "User Tab 2 - Google Chrome")
    exes[8] = "chrome.exe"
    d._ctrl = lambda h: {5: w_warp, 8: w_existing_chrome, 9: w_chrome}.get(h)
    seq3 = [[8], [8, 9]]

    def hwnds_chrome_user_then_new():
        titles[8] = "User Tab 2 - Google Chrome"
        return seq3.pop(0) if seq3 else [8, 9]

    d._hwnds = hwnds_chrome_user_then_new
    titles[8] = "User Tab 1 - Google Chrome"
    try:
        assert d.app("chrome.exe https://example.com", timeout=0.5, background=True) == "New Tab - Google Chrome"
        assert d.win is w_chrome
    finally:
        input_policy._enter_normal()


def test_chromium_tree_wakes_render_widget_host_hwnd_behind_pane(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    sent = []
    cached = []

    class FakeU32:
        def GetClassNameW(self, h, buf, n):
            cls = {42: "Chrome_WidgetWin_1", 101: "Chrome_RenderWidgetHostHWND"}.get(h, "")
            buf.value = cls
            return len(cls)

        def EnumChildWindows(self, h, cb, lp):
            if h == 42:
                cb(101, lp)
            return True

        def SendMessageTimeoutW(self, h, msg, wp, lp, flags, timeout, res_ptr):
            sent.append((h, msg, wp, lp, flags, timeout))
            return 1

    monkeypatch.setattr(uia, "_u32", FakeU32())
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.cr = object()
    d.auto = SimpleNamespace(
        ControlFromHandle=lambda h: SimpleNamespace(
            Element=SimpleNamespace(GetUpdatedCache=lambda cr: cached.append(("ctl", h)))
        )
    )
    hidden_tree = n("window", "WhatsApp", cls="Chrome_WidgetWin_1", rect=(0, 0, 800, 600),
                    children=[n("pane", "Canvas", cls="Intermediate D3D Window", rect=(0, 0, 800, 600))])
    woken_tree = n("window", "WhatsApp", cls="Chrome_WidgetWin_1", rect=(0, 0, 800, 600),
                   children=[n("document", "WhatsApp Web", rect=(0, 0, 800, 600),
                               children=[n("button", "Search", rect=(10, 10, 90, 40))])])
    walks = [hidden_tree, woken_tree]
    d._walk = lambda el: walks.pop(0)

    win = _Win(42, "WhatsApp", "Chrome_WidgetWin_1")
    win.Element = SimpleNamespace(BuildUpdatedCache=lambda cr: "root")
    tree = d._tree(win)

    assert sent == [(101, 0x003D, 0, -4, 0x0002, 100)]
    assert cached == [("ctl", 101)]
    assert any(node["role"] == "document" and node["children"] for node in flatten(tree))


def test_background_click_scrolls_tries_semantic_pattern_and_falls_back_to_virtual_click(monkeypatch):
    from types import SimpleNamespace
    from winhands import background_actions, background_mode, input_policy, uia

    session = SimpleNamespace(
        identity=SimpleNamespace(target_hwnd="77", target_pid=1, start_ticks="1", session="s" * 32),
        state="ACTIVE",
    )
    monkeypatch.setattr(background_mode, "_state", {
        **background_mode._state, "sessions": {"77": session}, "current": "77", "pins": {"77": "p"},
        "needs_observation": set(),
    })
    monkeypatch.setattr(background_actions, "_validate", lambda s: None)
    monkeypatch.setattr(background_actions, "_ready", lambda s: None)
    monkeypatch.setattr(uia, "_title", lambda h: "Google Chrome")
    monkeypatch.setattr(uia, "_rect", lambda h: (0, 0, 800, 600))
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 5, IsWindow=lambda h: True))
    monkeypatch.setattr(uia, "_restore_bg_zorder", lambda h, fg0: None)

    events = []
    monkeypatch.setattr(uia.inputs, "click_at", lambda x, y, btn, count: events.append(("click_at", x, y, btn, count)))

    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.deny, d.confirmed = [], False
    d.stop = lambda: None

    # 1. Off-screen element (0,0,0,0) with invoke=True -> scrolls into view then invokes semantically
    node1 = {"rid": (1,), "role": "button", "name": "Chat", "value": "", "rect": (0, 0, 0, 0),
             "focused": False, "enabled": True, "settable": False, "invoke": True, "checked": None,
             "selected": None, "el": object(), "children": []}
    # 2. React DataItemControl with invoke=True whose Invoke() fails -> falls back to inputs.click_at
    node2 = {"rid": (2,), "role": "data item", "name": "Iturra", "value": "", "rect": (100, 200, 180, 240),
             "focused": False, "enabled": True, "settable": False, "invoke": True, "checked": None,
             "selected": None, "el": object(), "children": []}
    d.reg.assign(77, [node1, node2])

    rects = {1: (0, 0, 0, 0), 2: (100, 200, 180, 240)}
    d._live = lambda rec: {"role": rec["role"], "name": rec["name"], "rect": rects[rec["rid"][0]]}

    class Ctl:
        def __init__(self, el):
            self.el = el

        def GetScrollItemPattern(self):
            def scroll_into_view(waitTime=0):
                events.append("scroll_into_view")
                rects[1] = (20, 40, 120, 80)
            return SimpleNamespace(ScrollIntoView=scroll_into_view)

        def GetInvokePattern(self):
            def invoke(waitTime=0):
                if self.el is node2["el"]:
                    raise RuntimeError("React DataItemControl invoke unsupported")
                events.append("invoke")
            return SimpleNamespace(Invoke=invoke)

    d._ctl = lambda rec: Ctl(rec["el"])

    input_policy._enter_background()
    try:
        d.click(1)
        assert events == ["scroll_into_view", "invoke"]

        events.clear()
        d.click(2)
        assert events == [("click_at", 140, 220, "left", 1)]
    finally:
        input_policy._enter_normal()


def test_wake_occluded_chromium_never_raises_zorder_or_toggles_layered(monkeypatch):
    from types import SimpleNamespace
    from winhands import input_policy, uia

    calls = []
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [90, 42])
    monkeypatch.setattr(uia, "_cloaked", lambda h: False)
    monkeypatch.setattr(uia, "_rect", lambda h: {90: (0, 0, 1920, 1020), 42: (0, 0, 1920, 1020)}.get(h, (0, 0, 0, 0)))
    monkeypatch.setattr(uia, "_is_window", lambda h: h in (42, 90))
    monkeypatch.setattr(uia, "_fg", lambda u32=None: 90)
    monkeypatch.setattr(uia, "_is_fg", lambda h: h == 90)
    monkeypatch.setattr(uia, "_chrome_rwh_hwnds", lambda h: [101] if h == 42 else [])
    monkeypatch.setattr(uia.time, "sleep", lambda s: calls.append(("sleep", round(s, 2))))
    monkeypatch.setattr(uia, "_restore_bg_zorder", lambda h, fg0: calls.append(("restore_bg", h, fg0)))

    class FakeU32:
        def IsWindowVisible(self, h):
            return True

        def IsIconic(self, h):
            return False

        def GetWindowLongW(self, h, idx):
            return 0x100  # non-transparent opaque user window & chrome window

        def SetWindowLongW(self, h, idx, val):
            raise AssertionError("SetWindowLongW(WS_EX_LAYERED) must never be called on background Chromium")

        def SetLayeredWindowAttributes(self, h, cr, alpha, flags):
            raise AssertionError("SetLayeredWindowAttributes must never be called on background Chromium")

        def SetWindowPos(self, h, after, x, y, cx, cy, flags):
            hv = int(getattr(h, "value", h))
            av = int(getattr(after, "value", after))
            assert flags & uia.SWP_NOZORDER, "SetWindowPos must preserve Z-order (SWP_NOZORDER)"
            assert flags & uia.SWP_NOACTIVATE, "SetWindowPos must never activate (SWP_NOACTIVATE)"
            calls.append(("swp", hv, av, flags))
            return True

        def NotifyWinEvent(self, evt, h, obj_id, child_id):
            calls.append(("notify", evt, int(getattr(h, "value", h)), obj_id, child_id))

        def RedrawWindow(self, h, rect, rgn, flags):
            calls.append(("redraw", int(getattr(h, "value", h)), flags))
            return True

        def SendMessageTimeoutW(self, h, msg, wp, lp, flags, timeout, res_ptr):
            calls.append(("smt", int(h), msg, wp, lp))
            return 1

    monkeypatch.setattr(uia, "_u32", FakeU32())

    assert uia._is_occluded_hwnd(42) is True
    assert uia._is_occluded_hwnd(90) is False
    assert uia._wake_occluded_chromium(42, hold_s=0.18) is True
    assert ("notify", uia.EVENT_OBJECT_LOCATIONCHANGE, 42, 0, 0) in calls
    assert (
        "swp",
        42,
        0,
        uia.SWP_NOZORDER | uia.SWP_NOACTIVATE | uia.SWP_NOMOVE | uia.SWP_NOSIZE | uia.SWP_FRAMECHANGED | uia.SWP_ASYNCWINDOWPOS,
    ) in calls
    assert ("redraw", 42, uia.RDW_INVALIDATE | uia.RDW_ALLCHILDREN) in calls
    assert ("smt", 42, 0x003D, 0, -4) in calls
    assert ("smt", 101, 0x003D, 0, -4) in calls
    assert ("sleep", 0.05) in calls
    assert calls[-1] == ("restore_bg", 42, 90)

    # Tree fallback gathers CurrentNativeWindowHandle on childless document/RWH and calls wake once
    walks = [
        n("window", "Chrome", cls="Chrome_WidgetWin_1", rect=(0, 0, 800, 600),
          children=[n("document", "", rect=(0, 0, 800, 600))]),
        n("window", "Chrome", cls="Chrome_WidgetWin_1", rect=(0, 0, 800, 600),
          children=[n("document", "Loaded", rect=(0, 0, 800, 600), children=[n("button", "OK")])]),
    ]
    el_doc = SimpleNamespace(CurrentNativeWindowHandle=333, GetUpdatedCache=lambda cr: None)
    walks[0]["children"][0]["el"] = el_doc
    monkeypatch.setattr(uia, "_chrome_rwh_hwnds", lambda h: [])
    woke_calls = []
    monkeypatch.setattr(uia, "_wake_occluded_chromium", lambda h: (woke_calls.append(h), True)[1])
    d = object.__new__(uia.Desk)
    d.cr = object()
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: None)
    d._walk = lambda el: walks.pop(0)
    win = _Win(42, "Chrome", "Chrome_WidgetWin_1")
    win.Element = SimpleNamespace(BuildUpdatedCache=lambda cr: "root")
    input_policy._enter_background()
    try:
        tree = d._tree(win)
    finally:
        input_policy._enter_normal()
    assert woke_calls == [42]
    assert any(node["role"] == "button" and node["name"] == "OK" for node in flatten(tree))


def test_chromium_dom_field_skips_setvalue_to_avoid_double_typing(monkeypatch):
    from types import SimpleNamespace
    from winhands import background_actions, background_mode, input_policy, uia

    monkeypatch.setattr(uia, "_class", lambda h: "Chrome_WidgetWin_1" if h == 77 else "")
    dom_rec = {"name": "Msg", "role": "edit", "cls": "", "settable": True, "hwnd": 77}
    omnibox_rec = {"name": "Address bar", "role": "edit", "cls": "OmniboxViewViews", "settable": True, "hwnd": 77}
    assert uia._is_chromium_dom_field(dom_rec) is True
    assert uia._is_chromium_dom_field(omnibox_rec) is False

    events = []
    session = SimpleNamespace(
        identity=SimpleNamespace(target_hwnd="77", target_pid=1, start_ticks="1", session="s" * 32),
        state="ACTIVE",
    )
    monkeypatch.setattr(background_mode, "_state", {
        **background_mode._state, "sessions": {"77": session}, "current": "77", "pins": {"77": "p"},
        "needs_observation": set(),
    })
    monkeypatch.setattr(background_actions, "_validate", lambda s: None)
    monkeypatch.setattr(background_actions, "_ready", lambda s: None)
    monkeypatch.setattr(uia, "_title", lambda h: "WhatsApp Web - Google Chrome")
    monkeypatch.setattr(uia.inputs, "click_at", lambda x, y: events.append(("click_at", x, y)))
    monkeypatch.setattr(uia.inputs, "text", lambda s: events.append(("text", s)))
    monkeypatch.setattr(uia.inputs, "press", lambda k: events.append(("press", k)))

    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.deny, d.confirmed = [], True
    d._id = lambda i, n, r: 1
    d._checked = lambda i, need_rect=False: (dom_rec, {"rect": (10, 20, 110, 60)})
    d._ctl = lambda rec: (_ for _ in ()).throw(AssertionError("SetValue must not run on Chromium DOM field"))

    input_policy._enter_background()
    try:
        d.type("hola", name="Msg", enter=True)
    finally:
        input_policy._enter_normal()
    assert events == [("click_at", 60, 40), ("text", "hola"), ("press", "enter")]


def test_settle_loop_adapts_budget_when_snapshot_is_expensive():
    from winhands import uia
    t = [0.0]
    calls = [0]

    def now():
        return t[0]

    def sleep(dt):
        t[0] += dt

    def expensive_snap():
        calls[0] += 1
        t[0] += 0.15  # heavy Chromium COM tree walk
        return {"lines": {1: '1 window "Chrome"'}}

    uia._settle_loop(expensive_snap, {1: '1 window "Chrome"'}, settle=0.6, now=now, sleep=sleep)
    assert calls[0] == 2
    assert t[0] <= 0.6


def test_desk_observe_caps_oversized_trees_under_offload_limit():
    from types import SimpleNamespace
    from winhands import uia
    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.flat, d.last, d.canvas, d.deny = {}, {}, {}, []
    w = SimpleNamespace(NativeWindowHandle=88, ProcessId=1, Name="BigApp")
    d.resolve = lambda target=None: w
    tree = n("window", "BigApp", rect=(0, 0, 1200, 900),
             children=[n("button", f"Btn {i}", rid=(5000 + i,)) for i in range(220)])
    def fake_snap(ctrl):
        flat = flatten(tree)
        d.reg.assign(ctrl.NativeWindowHandle, flat)
        d.flat[ctrl.NativeWindowHandle] = flat
        return [tree], flat
    d._snap = fake_snap
    info = d.observe(mode="tree")
    lines = info["text"].splitlines()
    assert len(lines) <= 155 and lines[-1].startswith("... +")
    assert len(d.reg.current[88]) == 221


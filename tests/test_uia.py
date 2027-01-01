import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import winhands
from winhands.tree import (Registry, canvas_like, collapse_lists, diff, flatten, prune, render, risky, role_name,
                           stale_reason)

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
             children=[n("pane", rect=(0, 10, 100, 90), cls="MSPaintView")])
    out = prune(tree, win_area=100 * 100)[0]
    assert out["children"][0].get("canvas") is True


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
    from winhands.tree import cap_lines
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
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "ShellExperienceHost.exe")
    assert uia.Desk._usable(Boom()) is False and uia.Desk._usable(Toast()) is False


def test_after_action_skips_tree_diff_on_canvas_windows(monkeypatch):
    from winhands import uia
    d = object.__new__(uia.Desk)

    class Win:
        NativeWindowHandle, Name = 42, "Minecraft"
    d.win, d.before, d.canvas = Win(), {42}, {42: True}
    d.ghosts, d.hidden, d.acted = {}, set(), True
    d._alive = lambda w: True
    d.observe = lambda *a, **k: (_ for _ in ()).throw(AssertionError("tree diff on a canvas window"))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [42])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Minecraft")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    out = d.after_action()
    assert "Minecraft" in out and "skipped" in out


def test_after_action_without_ui_action_skips_validation(monkeypatch):
    from winhands import uia
    d = object.__new__(uia.Desk)

    class Win:
        NativeWindowHandle, Name = 42, "Notepad"
    d.win, d.ghosts, d.acted = Win(), {}, False
    d._alive = lambda w: True
    d.observe = lambda *a, **k: (_ for _ in ()).throw(AssertionError("validated a run that did not act"))
    assert d.after_action() == 'window "Notepad" hwnd=42 (no UI action)'


def test_is_chat_matches_exe_or_window_title():
    from winhands.tree import is_chat
    assert is_chat("Discord.exe", "valorador | servidor - Discord")
    assert is_chat("chrome.exe", "(1) WhatsApp - Google Chrome")           # WhatsApp Web in a browser
    assert is_chat("ms-teams.exe", "") and is_chat("slack.exe", "") and is_chat("Signal.exe", "")
    assert is_chat("Telegram.exe", "") and is_chat("Messenger.exe", "")
    assert not is_chat("chrome.exe", "Cursos - Universidad Adolfo Ibáñez - Google Chrome")
    assert not is_chat("notepad.exe", "notes.txt")


def test_route_line_flags_target_foreground_mismatch():
    from winhands.tree import route_line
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
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: exe)
    d, sent = object.__new__(uia.Desk), []
    d.confirmed, d.win = confirmed, w
    d._nodes_now = lambda h: []  # nothing in the window tells a chat: only its name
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
    with pytest.raises(winhands.common.GuardBlocked):
        d.type("hi", enter=True)
    for spec in ("enter", "ctrl+enter"):
        with pytest.raises(winhands.common.GuardBlocked):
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
    with pytest.raises(winhands.common.GuardBlocked):
        d.key("enter")


def test_app_notes_when_window_could_not_be_brought_to_front(monkeypatch):
    from winhands import uia

    class Win:
        NativeWindowHandle, Name, ProcessId = 9, "Paint", 1

    def desk(front):
        d, calls = object.__new__(uia.Desk), []
        d._wins = lambda: {9: Win()} if calls else (calls.append(1) or {})
        d._usable, d._guard, d.stop, d._spawn, d._front = (lambda w: True), (lambda w: None), (lambda: None), \
            (lambda cmd, show=None: None), front
        d.win, d.hidden = None, set()
        return d
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [])
    monkeypatch.setattr(uia.inputs, "virtual", False)              # real input: the window is brought to front
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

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
    d.ghosts = {}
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

    def IsWindow(self, h):
        return True

    def IsIconic(self, h):
        return False


def _fake_titles(monkeypatch, titles={1: "Chrome", 2: "Abrir"}):
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [2, 1])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: titles.get(h, ""))


def test_wins_lists_owned_dialogs_that_uia_nests_under_their_owner(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")

    class Auto:
        def GetRootControl(self):
            return type("R", (), {"GetChildren": lambda s: [owner]})()  # UIA root: no dialog

        def ControlFromHandle(self, h):
            return {1: owner, 2: picker}[h]
    d = object.__new__(uia.Desk)
    d.auto, d.hidden = Auto(), set()
    _fake_titles(monkeypatch)
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: h == 2)
    assert d._wins() == {1: owner, 2: picker}
    d.hidden = {2}
    assert d._wins() == {1: owner}                                     # own overlay windows stay out


def test_after_action_targets_a_new_file_picker_with_its_full_tree(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d.before, d.canvas = owner, {1}, {}
    d.ghosts, d.hidden, d.acted = {}, set(), True
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {1: owner, 2: picker}[h]})()
    d._alive = lambda w: True
    d.observe = lambda *a, **k: {"text": f'window "{d.win.Name}"\n1 edit "Nombre de archivo"'}
    _fake_titles(monkeypatch)
    monkeypatch.setattr(winhands.winapi, "_u32", _U32())
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: h == 2)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    out = d.after_action()
    assert d.win is picker and 'window "Abrir"' in out and "Nombre de archivo" in out


def test_after_action_keeps_diffing_owned_menus(monkeypatch):
    from winhands import uia
    owner, menu = _Win(1, "Chrome"), _Win(2, "", "#32768")
    d = object.__new__(uia.Desk)
    d.win, d.before, d.canvas = owner, {1}, {}
    d.ghosts, d.hidden, d.acted = {}, set(), True
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {1: owner, 2: menu}[h]})()
    d._alive = lambda w: True
    d.observe = lambda target=None, mode="tree": {"text": f"mode={mode}"}
    _fake_titles(monkeypatch, {1: "Chrome", 2: ""})
    monkeypatch.setattr(winhands.winapi, "_u32", _U32(fg=1, owner_enabled=True))
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    assert d.after_action() == "mode=diff" and d.win is owner


def test_resolve_redirects_a_blocked_target_to_its_modal_dialog(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d.deny, d.ghosts = owner, [], {}
    d._alive = lambda w: True
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {1: owner, 2: picker}[h]})()
    monkeypatch.setattr(winhands.winapi, "_dialog_of", lambda h: 2 if h == 1 else None)
    monkeypatch.setattr(winhands.winapi, "_u32", _U32())
    assert d.resolve() is picker                       # the picker opened late: still found
    assert d.resolve(1) is picker                      # an explicit owner target is blocked too
    monkeypatch.setattr(winhands.winapi, "_u32", _U32(owner_enabled=True))
    assert d.resolve() is owner                        # modeless dialogs (Find) never hijack


def test_resolve_finds_the_dialog_of_a_minimized_owner(monkeypatch):
    """A dialog opened by a parked (ghost) window is hidden with it once the run re-minimizes the owner:
    resolve parks the owner again first, so the dialog shows up and is the target."""
    from winhands import uia
    owner, picker = _Win(1, "Bloc de notas"), _Win(2, "Guardar como", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d.deny, d.ghosts = owner, [], {}
    d._alive = lambda w: True
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {1: owner, 2: picker}[h]})()
    parked = []
    d.ensure_ghost = parked.append
    monkeypatch.setattr(winhands.winapi, "_dialog_of", lambda h: 2 if h == 1 and parked else None)
    monkeypatch.setattr(winhands.winapi, "_u32", _U32())
    assert d.resolve() is picker and parked[0] == 1

def test_foreground_info_reports_a_targeted_dialog_itself(monkeypatch):
    from winhands import uia
    picker = _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d._alive = picker, (lambda w: True)
    monkeypatch.setattr(winhands.winapi, "_u32", _U32(fg=2))
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: {1: "Chrome", 2: "Abrir"}[h], raising=False)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1, raising=False)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "chrome.exe")
    info = d.foreground_info()
    assert info["hwnd"] == 2 and "MISMATCH" not in winhands.tree.route_line(d._info(picker), info)
    d.win = _Win(1, "Chrome")                       # targeting the owner: the dialog still counts as it
    assert d.foreground_info()["hwnd"] == 1


def _menu_desk(monkeypatch, bar):
    """Desk whose target window has the classic menu `bar`: {"&Archivo": {"&Nuevo\tCtrl+N": 101, ...}}."""
    from types import SimpleNamespace
    from winhands import uia
    menus, posted = {1: bar}, []

    def handle(m):
        menus[id(m)] = m
        return id(m)

    def items(hm):
        return list(menus[hm].items())

    def get_string(hm, i, buf, n, flags):
        buf.value = items(hm)[i][0]
        return len(buf.value)
    fake = SimpleNamespace(
        GetMenu=lambda h: 1, GetMenuItemCount=lambda hm: len(menus[hm]), GetMenuStringW=get_string,
        GetSubMenu=lambda hm, i: handle(items(hm)[i][1]) if isinstance(items(hm)[i][1], dict) else 0,
        GetMenuItemID=lambda hm, i: 0xFFFFFFFF if isinstance(items(hm)[i][1], dict) else items(hm)[i][1],
        PostMessageW=lambda h, m, wp, lp: posted.append((h, m, wp, lp)) or 1)
    monkeypatch.setattr(winhands.winapi, "_mu", fake)
    d = object.__new__(uia.Desk)
    d.confirmed, d.acted = False, False
    d.resolve = lambda target=None: SimpleNamespace(NativeWindowHandle=77)
    return d, posted


BAR = {"&Archivo": {"&Nuevo\tCtrl+N": 101, "&Abrir...\tCtrl+A": 102, "&Eliminar": 103},
       "&Edición": {"&Deshacer\tCtrl+Z": 201}}


def test_menu_posts_the_command_of_the_named_item(monkeypatch):
    d, posted = _menu_desk(monkeypatch, BAR)
    assert d.menu("Archivo", "Abrir...") == "abrir"
    assert posted == [(77, 0x0111, 102, 0)] and d.acted


def test_menu_matches_a_prefix_ignoring_case_and_mnemonics(monkeypatch):
    d, posted = _menu_desk(monkeypatch, BAR)
    d.menu("edic", "DESHACER")
    assert posted == [(77, 0x0111, 201, 0)]


def test_menu_lists_the_items_it_saw_when_one_is_missing(monkeypatch):
    import pytest
    d, posted = _menu_desk(monkeypatch, BAR)
    with pytest.raises(LookupError, match="abrir"):
        d.menu("Archivo", "Guardar")
    with pytest.raises(LookupError, match="submenu"):
        d.menu("Archivo")
    assert posted == []


def test_risky_menu_needs_confirm(monkeypatch):
    import pytest
    from winhands import uia
    d, posted = _menu_desk(monkeypatch, BAR)
    with pytest.raises(winhands.common.GuardBlocked):
        d.menu("Archivo", "Eliminar")
    d.confirmed = True
    d.menu("Archivo", "Eliminar")
    assert posted == [(77, 0x0111, 103, 0)]


def test_ghost_book_mirrors_parked_windows_to_a_file(monkeypatch, tmp_path):
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    book = winhands.parking.GhostBook()
    wp = winhands.winapi._WP(uia.ctypes.sizeof(winhands.winapi._WP), 2, 2)
    wp.rcNorm.left, wp.rcNorm.top, wp.rcNorm.right, wp.rcNorm.bottom = 10, 20, 810, 620
    book[5] = wp
    saved = winhands.desk_browser.json.loads(winhands.parking._ghost_file().read_text(encoding="utf-8"))
    assert saved == {"5": [2, 2, 0, 0, 0, 0, 10, 20, 810, 620]}
    book.pop(5, None)
    assert not winhands.parking._ghost_file().exists()


def test_recover_ghosts_puts_back_windows_left_by_a_dead_winhands(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: pid == 222)
    left = {5: -16000, 6: 100, 7: -16000}  # 6 was already moved back by the user; 7 belongs to a live winhands
    placed = []

    def rect(h, r):
        r._obj.left = left[h]
        return 1
    moved = []
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, GetWindowRect=rect,
                                                       IsIconic=lambda h: 0, IsWindowVisible=lambda h: 1,
                                                       ShowWindow=lambda h, c: 1,
                                                       SetWindowPlacement=lambda h, wp: placed.append(h) or 1,
                                                       SetWindowPos=lambda h, *a: moved.append((h, a[1], a[2])) or 1))
    monkeypatch.setattr(winhands.parking, "_owned_offscreen", lambda h: [9] if h == 5 else [])  # its parked "Guardar como"
    restored = []
    monkeypatch.setattr(winhands.winapi, "_owned", lambda h: [9] if h == 5 else [])
    monkeypatch.setattr(winhands.winapi, "_restore_alpha", restored.append)          # left transparent: visible again
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    row = [0, 2, 0, 0, 0, 0, 10, 20, 810, 620]
    (tmp_path / "ghosts-111.json").write_text(winhands.desk_browser.json.dumps({"5": row, "6": row}), encoding="utf-8")
    (tmp_path / "ghosts-222.json").write_text(winhands.desk_browser.json.dumps({"7": row}), encoding="utf-8")
    assert winhands.parking.recover_ghosts() == 1
    assert placed == [5]
    assert moved == [(9, 70, 80)]  # the dialog goes back on screen, near where its owner returns
    assert restored == [9]
    assert not (tmp_path / "ghosts-111.json").exists() and (tmp_path / "ghosts-222.json").exists()


def _dead_session(monkeypatch, tmp_path, rect, norm, iconic, front=0, row=None):
    """Window 5, parked by a winhands that died, is at `rect` now and `norm` is where Windows would restore it."""
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: False)
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_screen_area", lambda r: (-1920, 0, 0, 1032) if r[0] < 0 else (0, 0, 1920, 1032))
    monkeypatch.setattr(winhands.parking, "_owned_offscreen", lambda h: [])
    monkeypatch.setattr(winhands.winapi, "_owned", lambda h: [])
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    placed, moved = [], []

    def fill(r, v):
        r.left, r.top, r.right, r.bottom = v
        return 1

    def place(h, p):
        n = p._obj.rcNorm
        placed.append((p._obj.showCmd, p._obj.flags & 2, (n.left, n.top, n.right, n.bottom)))
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsWindowVisible=lambda h: 1, IsIconic=lambda h: iconic, ShowWindow=lambda h, c: 1,
        GetForegroundWindow=lambda: front, GetWindowRect=lambda h, p: fill(p._obj, rect),
        GetWindowPlacement=lambda h, p: fill(p._obj.rcNorm, norm), SetWindowPlacement=place,
        SetWindowPos=lambda *a: moved.append(a) or 1))
    (tmp_path / "ghosts-111.json").write_text(winhands.desk_browser.json.dumps({"5": row or [0, 2, 0, 0, 0, 0, 10, 20, 810, 620]}),
                                              encoding="utf-8")
    return winhands.parking.recover_ghosts(), placed, moved


GONE, HOME_RECT, CORNER = (-32000, -32000, -31800, -31960), (10, 20, 810, 620), (-2690, 0, -1874, 600)


def test_a_parked_window_that_was_minimized_opens_in_its_place_after_its_session_died(monkeypatch, tmp_path):
    parked = (-16000, 0, -15200, 600)
    for row, big in (([0, 2, 0, 0, 0, 0, *HOME_RECT], 0), ([0, 3, 0, 0, 0, 0, *HOME_RECT], 2)):
        n, placed, _ = _dead_session(monkeypatch, tmp_path, GONE, parked, iconic=1, row=row)
        assert n == 1 and placed == [(7, big, HOME_RECT)]                # still minimized: only where it opens changes
    n, placed, _ = _dead_session(monkeypatch, tmp_path, GONE, (100, 100, 900, 700), iconic=1)
    assert n == 0 and placed == []                                       # it opens on the screen already


def test_a_sliver_left_by_a_dead_session_is_put_back(monkeypatch, tmp_path):
    n, placed, _ = _dead_session(monkeypatch, tmp_path, CORNER, CORNER, iconic=0)
    assert n == 1 and placed == [(7, 0, HOME_RECT)]
    n, placed, moved = _dead_session(monkeypatch, tmp_path, CORNER, CORNER, iconic=0, front=5)
    assert n == 1 and placed == [(9, 0, HOME_RECT)] and moved == []      # the user opened it: they get to see it


def test_window_entry_picks_the_original_browser_window():
    from winhands.browser import window_entry
    names = ["Nueva ventana", "PruebaUno y 1 pestaña más", "Correo - Outlook y 5 pestañas más"]
    assert window_entry(names, "Correo - Outlook - Brave") == 2
    assert window_entry(names, "PruebaUno - Brave") == 1
    assert window_entry(["New window", "Inbox and 2 more tabs"], "Inbox - Google Chrome") == 0 + 1
    assert window_entry(["Nueva ventana", "Un título muy largo que Chromium cort…"],
                        "Un título muy largo que Chromium corta al final - Brave") == 1
    assert window_entry(["Nueva ventana", "Solo"], "Otra cosa - Brave") == 1   # the only other window
    assert window_entry(names, "Otra cosa - Brave") is None                    # ambiguous: do not guess
    assert window_entry(["Nueva ventana"], "PruebaUno - Brave") is None



def _parking_desk(monkeypatch, owner_enabled=False, cls="#32770", left=0):
    from types import SimpleNamespace
    from winhands import uia
    moves = []

    def rect(h, r):
        r._obj.left, r._obj.top = (-16000, 0) if h == 1 else (left, 63)
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: 1, IsWindowEnabled=lambda h: owner_enabled, GetWindowRect=rect, IsWindow=lambda h: 1,
        SetWindowPos=lambda h, after, x, y, *a: moves.append((h, x, y)) or 1))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: cls)
    d = object.__new__(uia.Desk)
    d.ghosts, d.parked = {1: object()}, {}
    d._park_lock = uia.threading.Lock()
    return d, moves


def test_a_dialog_of_a_parked_window_is_moved_off_screen_and_back(monkeypatch):
    d, moves = _parking_desk(monkeypatch)
    d._park_dialog(2)                      # "Guardar como" showed at (0, 63) on the user's screen
    assert moves == [(2, -15940, 60)] and d.parked == {2: (1, 0, 63)}
    d._unpark(1)                           # the owner leaves the parking: the dialog goes back to (0, 63)
    assert moves[-1] == (2, 0, 63) and d.parked == {}


def test_only_dialogs_of_parked_windows_are_moved(monkeypatch):
    d, moves = _parking_desk(monkeypatch, owner_enabled=True, cls="tooltips_class32")
    d._park_dialog(2)                      # a tooltip of the parked window: left alone
    d.ghosts = {}
    d._park_dialog(3)                      # owner not parked: left alone
    assert moves == []


def test_browser_action_maps_only_the_browsers_own_shortcuts():
    from winhands.browser import browser_action
    assert browser_action("ctrl+t") == ("button", "new_tab")
    assert browser_action("Control+W") == ("close_tab", None)
    assert browser_action("ctrl+shift+tab") == ("tab", "prev") and browser_action("ctrl+3") == ("tab", 2)
    assert browser_action("ctrl+9") == ("tab", "last") and browser_action("f5") == ("button", "reload")
    for page_key in ("ctrl+a", "ctrl+c", "ctrl+v", "ctrl+s", "enter", "ctrl+enter"):
        assert browser_action(page_key) is None  # the page / web app handles these: they go as keys


def _browser_desk(monkeypatch, exe="brave.exe"):
    from types import SimpleNamespace
    from winhands import uia
    tree = n("window", "Brave", rect=(0, 0, 1000, 700), children=[
        n("tab item", "Correo", rect=(0, 0, 200, 40), selected=False),
        n("tab item", "Power Apps", rect=(200, 0, 400, 40), selected=True,
          children=[n("button", "Cerrar", rect=(370, 10, 390, 30))]),
        n("button", "Nueva pestaña", rect=(400, 0, 440, 40)),
        n("button", "Volver a cargar", rect=(80, 50, 110, 80))])
    clicks = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: exe)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **k: clicks.append((x, y)))
    d = object.__new__(uia.Desk)
    d.ghosts, d._tree = {}, (lambda w, ghost=False: tree)
    w = SimpleNamespace(NativeWindowHandle=5, ProcessId=1)
    return d, w, clicks


def test_browser_shortcuts_are_done_on_the_browsers_own_buttons(monkeypatch):
    d, w, clicks = _browser_desk(monkeypatch)
    assert d._browser_key(w, "ctrl+t") and clicks[-1] == (420, 20)    # "Nueva pestaña"
    assert d._browser_key(w, "ctrl+w") and clicks[-1] == (380, 20)    # "Cerrar" of the selected tab
    assert d._browser_key(w, "ctrl+tab") and clicks[-1] == (100, 20)  # next tab wraps to the first
    assert d._browser_key(w, "ctrl+1") and clicks[-1] == (100, 20)
    assert not d._browser_key(w, "ctrl+a") and len(clicks) == 4       # page keys are not touched


def test_electron_apps_keep_their_shortcuts_as_keys(monkeypatch):
    d, w, clicks = _browser_desk(monkeypatch, exe="Discord.exe")
    assert not d._browser_key(w, "ctrl+t") and clicks == []


def test_focus_never_takes_the_screen_from_the_user_unasked(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import uia
    calls = []
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 99, GetAncestor=lambda h, f: h,
                                                       IsIconic=lambda h: 0, ShowWindow=lambda *a: calls.append(a),
                                                       SetForegroundWindow=lambda h: calls.append(h) or 1))
    monkeypatch.setattr(uia.inputs, "real_input_block", lambda steal=False: "the user's window 'Juego' is in front")
    d = object.__new__(uia.Desk)
    w = SimpleNamespace(NativeWindowHandle=42, Name="Bloc de notas")
    with pytest.raises(uia.inputs.ForegroundBlocked, match="Juego"):
        d._front(w)
    assert calls == []                                        # the game keeps the screen


def test_app_never_leaves_the_users_window_behind_the_new_one(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    class Win:
        NativeWindowHandle, Name, ProcessId = 9, "Bloc de notas", 1
    fg, spawned, given, below = [77], [], [], []
    d, calls = object.__new__(uia.Desk), []
    d._wins = lambda: {9: Win()} if calls else (calls.append(1) or {})
    d._usable, d._guard, d.stop = (lambda w: True), (lambda w: None), (lambda: None)
    d._spawn = lambda cmd, show=None: (spawned.append(show), fg.__setitem__(0, 9))  # the app grabs the screen
    d.win, d.hidden = None, set()
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [])
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: h == 77)       # the user's game
    monkeypatch.setattr(winhands.focus, "_give_foreground", lambda h: (given.append(h), fg.__setitem__(0, h)))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: fg[0], IsWindow=lambda h: 1, IsIconic=lambda h: 0,
        SetWindowPos=lambda h, after, *a: below.append((h, after))))
    out = d.app("notepad")
    assert spawned == [4] and given == [77] and below == [(9, 77)] and "behind the user's window" in out
    monkeypatch.setattr(uia.inputs, "consent", True)                  # the user asked to see it: it may come up
    fg[0], spawned[:], given[:], calls[:] = 77, [], [], []
    assert d.app("notepad") == "Bloc de notas" and spawned == [None] and given == []


def test_typing_into_a_field_never_brings_its_window_up(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    calls, fg = [], [77]
    ctl = SimpleNamespace(NativeWindowHandle=5, GetValuePattern=lambda: SimpleNamespace(
        SetValue=lambda v, waitTime=0: (calls.append(("SetValue", v)), fg.__setitem__(0, 9))))
    d = object.__new__(uia.Desk)
    d._ctl = lambda rec: ctl
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(uia.inputs, "_u32", SimpleNamespace(
        SendMessageTimeoutW=lambda h, m, w, l, *a: (calls.append(("msg", h, m, l)), 1 if m == 0x00C2 else 0)[1]
    ))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: calls.append(("vtext", s, hwnd)))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: fg[0]))
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: h == 77)
    monkeypatch.setattr(winhands.focus, "_give_foreground", lambda h: (calls.append(("give", h)), fg.__setitem__(0, h)))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Edit")                 # classic Win32 edit (Notepad)
    d._set_text({}, "hola")
    assert [c[:3] for c in calls] == [("msg", 5, 0x00B1), ("msg", 5, 0x00C2)] and fg == [77]
    calls.clear()
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Scintilla")            # Scintilla falls back to vtext
    d._set_text({}, "hola")
    assert calls == [("msg", 5, 0x00B1, -1), ("vtext", "hola", 5)] and fg == [77]
    calls.clear()
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "HwndWrapper")          # WPF/UWP field: UIA, then give back
    d._set_text({}, "chao")
    assert calls == [("SetValue", "chao"), ("give", 77)] and fg == [77]


def test_copy_reads_win32_richedit_directly_without_spanish_ctrl_a(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    from winhands import uia
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.acted = False
    d._reset_wake = lambda h=None: None
    d._id = lambda i, n, r: 1
    d._checked = lambda i: ({"hwnd": 100, "role": "document"}, {"rect": (0, 0, 200, 200)})
    d._ctl = lambda rec: SimpleNamespace(NativeWindowHandle=200, HasKeyboardFocus=True)
    text = "hola winhands 🚀"

    def fake_send(h, msg, w, l, flags, timeout, res_ptr):
        if msg == 0x000E:  # WM_GETTEXTLENGTH
            ctypes.cast(res_ptr, ctypes.POINTER(ctypes.c_size_t)).contents.value = len(text)
            return 1
        if msg == 0x000D:  # WM_GETTEXT
            raw = (text + "\0").encode("utf-16-le")
            ctypes.memmove(l, raw, len(raw))
            ctypes.cast(res_ptr, ctypes.POINTER(ctypes.c_size_t)).contents.value = len(text)
            return 1
        return 0

    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_u32", SimpleNamespace(SendMessageTimeoutW=fake_send))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "RichEditD2DPT")
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **k: pytest.fail("should not send Ctrl+A to Win32 RichEdit"))
    assert d.copy(1) == text


def _guard(monkeypatch, fg_user=77, driven_pid=500, idle=5.0, under_cursor=0, consent=False):
    from types import SimpleNamespace
    from winhands import uia
    gave = []
    pids = {77: 100, 78: 300, 9: 500, 10: 500, 11: 500}    # 77 user's game, 78 another app, 9/10/11 driven (Notepad)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: pids.get(h, 0))
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: h in (77, 78, 9, 10))
    monkeypatch.setattr(winhands.focus, "_give_foreground", lambda h: gave.append(h) or True)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Shell_TrayWnd" if h == 1 else "X")
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: idle)
    monkeypatch.setattr(uia.inputs, "consent", consent)

    def cursor_root(p):
        return under_cursor
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: (h if f == 2 else {10: 9}.get(h, h)), IsWindow=lambda h: 1,
        GetCursorPos=lambda p: 1, WindowFromPoint=cursor_root, SetForegroundWindow=lambda h: 0))
    d = SimpleNamespace(ghosts={9: object()}, detached={}, win=None)
    g = winhands.focus.FocusGuard(d)
    g.user, g.until, g.hwnds = fg_user, float("inf"), {9}  # read on the run's thread, never by the hook
    g.thread = SimpleNamespace(is_alive=lambda: True, ident=-1)  # no real hook thread in unit tests
    return g, gave


def test_focus_guard_gives_the_screen_back_when_a_driven_app_takes_it(monkeypatch):
    g, gave = _guard(monkeypatch)
    g.check(9)                                             # Notepad activated itself
    g.check(10)                                            # its dialog too
    assert gave == [77, 77] and g.user == 77


def test_focus_guard_follows_the_user(monkeypatch):
    g, gave = _guard(monkeypatch, idle=0.1)
    g.check(78)                                            # the user alt-tabbed to another app of theirs
    assert gave == [] and g.user == 78
    g, gave = _guard(monkeypatch)
    g.check(78)                                            # nobody touched anything: not the user, give it back
    assert gave == [77] and g.user == 77
    g, gave = _guard(monkeypatch, idle=0.1, under_cursor=9)  # a driven window is never the user's while it works:
    g.check(9)                                               # Chromium activates itself on background input
    assert gave == [77] and g.user == 77
    g, gave = _guard(monkeypatch, consent=True)            # the user OK'd taking the screen for this run
    g.check(9)
    assert gave == []


def test_focus_guard_gives_back_a_driven_app_even_while_the_user_plays(monkeypatch):
    g, gave = _guard(monkeypatch, idle=0.05)               # the user is pressing keys in their game
    g.check(9)                                             # Brave (driven) jumped up: not clicked by the user
    assert gave == [77] and g.user == 77


def test_focus_guard_does_not_fight_forever(monkeypatch):
    g, gave = _guard(monkeypatch)
    for _ in range(10):
        g.check(9)
    assert len(gave) == 6


def test_a_dialog_of_a_parked_window_is_faded_until_parked(monkeypatch):
    import threading
    from types import SimpleNamespace
    from winhands import uia
    ex, calls = {20: 0}, []
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: {3: 5, 1: 1}[f], GetDesktopWindow=lambda: 1, IsWindow=lambda h: 1,
        GetWindowLongW=lambda h, i: ex[h], SetWindowLongW=lambda h, i, v: ex.__setitem__(h, v),
        SetLayeredWindowAttributes=lambda h, k, a, f: calls.append(("alpha", a)),
        RedrawWindow=lambda *a: calls.append("redraw")))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "#32770")         # a Win32 dialog (Guardar como)
    d = object.__new__(uia.Desk)
    d.ghosts, d.faded, d._park_lock = {5: object()}, set(), threading.Lock()
    d._park = lambda h: calls.append("parked")
    d._fade_new(20)                                        # created: invisible before it can show
    assert ex[20] & 0x80000 and calls == [("alpha", 0)] and d.faded == {20}
    d._park_dialog(20)                                     # shown: off-screen first, then visible again
    assert calls[1:] == ["parked", "redraw"] and not ex[20] & 0x80000 and d.faded == set()


def test_a_driven_window_in_front_when_a_step_starts_is_never_taken_for_the_users(monkeypatch):
    from winhands import uia
    g, gave = _guard(monkeypatch)
    monkeypatch.setattr(winhands.winapi, "_fast_gil", lambda on: None)
    g._driven = lambda: {9}
    fg = [9]
    winhands.winapi._u32.GetForegroundWindow = lambda: fg[0]
    g.arm()                                                # Brave grabbed the screen after the last step
    assert gave == [77] and g.user == 77                   # the user's window gets it back, and stays theirs
    fg[0] = 78
    g.arm()                                                # the user moved to another window of theirs
    assert g.user == 78 and gave == [77]


def test_parked_windows_wait_for_the_next_step_and_go_back_when_idle(monkeypatch):
    from winhands import uia
    d = object.__new__(uia.Desk)
    released = []
    d.ghosts, d.last_ghost_use = {5: object()}, uia.time.monotonic()
    d.release_ghosts = lambda: released.append(1)
    assert not d.release_idle(30) and released == []        # the agent is between steps: stays parked
    d.last_ghost_use -= 31
    assert d.release_idle(30) and released == [1]           # unused for 30 s: back to the taskbar


def test_an_apps_own_popup_is_never_restyled(monkeypatch):
    import threading
    from types import SimpleNamespace
    from winhands import uia
    calls = []
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetAncestor=lambda h, f: {3: 5, 1: 1}[f], GetDesktopWindow=lambda: 1))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")  # Chromium's autofill list
    monkeypatch.setattr(winhands.winapi, "_fade", lambda h: calls.append(h) or True)
    d = object.__new__(uia.Desk)
    d.ghosts, d.faded, d._park_lock = {5: object()}, set(), threading.Lock()
    d._fade_new(20)
    assert calls == [] and d.faded == set()


def test_focus_guard_lets_an_app_of_the_user_come_up_between_steps(monkeypatch):
    g, gave = _guard(monkeypatch)
    g.until = uia_time() + 30                              # between steps: the agent is thinking
    g.check(78)                                            # the user's game finished loading by itself
    assert gave == [] and g.user == 78
    g, gave = _guard(monkeypatch)
    g.until = uia_time() + 30
    g.check(11)                                            # another window of the driven app (pid 500)
    assert gave == [77] and g.user == 77


def uia_time():
    from winhands import uia
    return uia.time.monotonic()


def test_focus_guard_lets_the_user_pick_a_parked_window(monkeypatch):
    g, gave = _guard(monkeypatch, idle=0.1)
    picked = []
    g.on_summon = picked.append
    g.check(1)                                             # the user clicked the taskbar...
    g.check(9)                                             # ...on the parked window's button: theirs now
    assert gave == [] and picked == [9] and g.user == 9 and 9 not in g.hwnds
    g, gave = _guard(monkeypatch, idle=0.1)
    g.check(9)                                             # Brave jumped up while the user plays: back
    assert gave == [77] and g.user == 77


def test_prune_drops_duplicate_text_child_and_trim_browser_chrome():
    from winhands.tree import trim_browser_chrome
    dup_one = n("group", "Planifica", children=[n("text", "Planifica"), n("button", "Abrir")])
    assert [c["role"] for c in prune(dup_one, win_area=10_000)] == ["button"]  # deduped + single-child group unwrapped
    dup_two = n("group", "Planifica", children=[n("text", "Planifica"), n("button", "Abrir"), n("button", "Cerrar")])
    out = prune(dup_two, win_area=10_000)[0]
    assert [c["role"] for c in out["children"]] == ["button", "button"]

    browser = n("window", "App - Brave", children=[
        n("button", "Brave Shields"),
        n("tool bar", "Marcadores", children=[n("hyperlink", "Importar")]),
        n("edit", "Barra de direcciones", value="https://make.powerapps.com", settable=True),
        n("tab item", "Power Apps", selected=True, children=[n("button", "Cerrar")]),
        n("button", "Nueva pestaña"),
        n("document", "Power Apps Studio", children=[n("button", "Guardar")]),
    ])
    trimmed = trim_browser_chrome(browser)
    roles_names = [(c["role"], c["name"]) for c in trimmed["children"]]
    assert roles_names == [
        ("edit", "Barra de direcciones"),
        ("tab item", "Power Apps"),
        ("button", "Nueva pestaña"),
        ("document", "Power Apps Studio"),
    ]
    assert trimmed["children"][1]["children"] == []        # tab close clutter omitted in render
    assert trimmed["children"][3]["children"][0]["name"] == "Guardar"

    no_doc = n("window", "Brave", children=[n("button", "Brave Shields"), n("pane", canvas=True)])
    assert trim_browser_chrome(no_doc) is no_doc


def test_focus_guard_background_target_and_user_minimize(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    # 1. Background target (not minimized, behind game 77) is included in _driven()
    d = SimpleNamespace(ghosts={}, detached={}, win=_Win(9, "Brave"), _is_internal_min=lambda h: False)
    g.desk = d
    winhands.winapi._u32.GetForegroundWindow = lambda: 77
    winhands.winapi._u32.IsIconic = lambda h: False
    assert 9 in g._driven()
    # 2. User minimizes their game (IsIconic(77) == True) -> Brave underneath becomes theirs to watch
    winhands.winapi._u32.IsIconic = lambda h: h == 77
    g.check(9)
    assert gave == [] and g.user == 9 and 9 not in g.hwnds
    # 3. User minimizes driven Brave -> on_minimize fires unless it is an internal minimize
    minimized = []
    g.on_minimize = minimized.append
    g.target = 9
    g.until = uia_time() + 30
    g._min_event(None, 0x0016, 9, 0, 0, 0, 0)
    assert minimized == [9] and 9 in g.hwnds
    d._is_internal_min = lambda h: h == 9
    g._min_event(None, 0x0016, 9, 0, 0, 0, 0)
    assert minimized == [9]                                # internal minimize ignored
    # 4. A window detached mid-run (added to d.ghosts/d.detached after arm(), or newly spawned by driven PID) is guarded
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    g.check(11)                                            # new window of driven PID 500 spawned mid-run (before ghosts)
    assert gave == [77] and g.user == 77
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    g.desk.ghosts[11] = object()                           # newly detached mid-run: not in g.hwnds yet
    g.check(11)
    assert gave == [77] and g.user == 77
    # 5. _match prefers name match over value-only match (e.g. textarea over address bar containing same URL text)
    d2 = object.__new__(uia.Desk)
    addr = n("edit", "Barra de direcciones", value="data:text/html,<textarea aria-label='FormulaFX'>")
    area = n("edit", "FormulaFX", value="")
    assert d2._match([addr, area], "edit", "FormulaFX")[0] is area


def test_chromium_set_value_and_paste_restore_clipboard(monkeypatch):
    from winhands import uia
    sent, clip = [], ["original"]
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(winhands.clipboard, "_clip_set", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: sent.append(("click", x, y, hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, hwnd=None: sent.append(("key", spec, hwnd, clip[0])))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: sent.append(("text", s, hwnd)))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    # Monaco edit often reports settable=False; set_value still works on Chromium edit via paste
    rec = {"hwnd": 55, "role": "edit", "name": "Formula", "settable": False}
    live = {"rect": (10, 20, 110, 40)}
    d._id = lambda i, name, role: 1
    d._checked = lambda i: (rec, live)

    d.set_value(1, "If(\n  IsBlank(x),\n  Notify(\"ok\")\n)")
    assert ("click", 60, 30, 55) in sent
    assert any(s[:3] == ("key", "ctrl+v", 55) and "IsBlank(x)" in s[3] for s in sent)
    assert clip[0] == "original"                           # previous clipboard restored


def test_wake_page_wakes_covered_chromium_without_activating(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    calls = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Power Apps - Brave")
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.parking, "_ghost_edge", lambda w, hp, skip_hwnd=0: (-3840 + 1, 0))
    monkeypatch.setattr(winhands.winapi, "_rect_covered", lambda box, target_hwnd=0: False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    # Window 88 (other monitor) does not overlap 9; window 50 (Monitor 1) overlaps 9 -> pulse slots back behind 50!
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [88, 50, 9])

    def fake_rect(h, r):
        box = {88: (-1920, 0, 0, 1020), 50: (0, 0, 1920, 1020), 9: (0, 0, 1920, 1020)}[h]
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = box
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 88,
        IsIconic=lambda h: 0,
        GetWindowLongW=lambda h, i: 0,
        GetWindowRect=fake_rect,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: calls.append(("pos", h, after, x, y, fl)) or 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts, d._internal_min = {}, {}
    canvas_tree = n("window", "Brave", children=[n("pane", canvas=True)])
    assert d._wake_page(9, canvas_tree) is True
    # Pure SetWindowPos edge peek to uncovered edge (HWND_BOTTOM), then right back behind covering window 50!
    assert calls[0] == ("pos", 9, 1, -3839, 0, 0x0010)
    assert calls[1] == ("pos", 9, 50, 0, 0, 0x0010)
    assert d._wake_page(9, canvas_tree) is False           # once per window + title
    # After an action/reload (past cooldown), _reset_wake lets _wake_page wake the new renderer even with same title
    d._reset_wake(9)
    d._wake_ts[9] -= 2.0
    assert d._wake_page(9, canvas_tree) is True
    doc_tree = n("window", "Brave", children=[n("document", "App", children=[n("button", "OK")])])
    assert d._wake_page(10, doc_tree) is False             # already has document: untouched


def test_type_into_chromium_address_bar_replaces_url_via_ctrl_a_paste(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    sent, pasted = [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "notify_move", lambda x, y: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: sent.append(("click", hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, hwnd=None: sent.append(("key", spec, hwnd)))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    rec = {"hwnd": 9, "role": "edit", "name": "Barra de direcciones y de búsqueda", "settable": True}
    d._id = lambda i, name, role: 11
    d._checked = lambda i: (rec, {"rect": (100, 50, 900, 80)})
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._chat_guard = lambda w, **k: None
    d.paste = lambda text, hwnd=None: pasted.append((text, hwnd))
    d.type("https://make.powerapps.com", id=11, enter=True)
    assert sent == [("click", 9), ("key", "ctrl+a", 9), ("key", "enter", 9)]
    assert pasted == [("https://make.powerapps.com", 9)]


def test_focus_guard_give_back_slots_jumped_dialog_behind_users_window(monkeypatch):
    slotted = []
    g, gave = _guard(monkeypatch, fg_user=77)
    from winhands import uia
    winhands.winapi._u32.IsIconic = lambda h: False
    winhands.winapi._u32.SetWindowPos = lambda h, after, *a: slotted.append((h, after)) or 1
    g.check(10)                                            # modal dialog (#32770) owned by driven window 9
    assert gave == [77] and slotted == [(10, 77)]          # foreground back + dialog pushed behind 77


def test_background_chromium_scroll_falls_back_from_dropped_wm_mousewheel(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    sent = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: sent.append(("click", x, y, hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, times=1, hwnd=None: sent.append(("key", spec, times, hwnd)))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    rec = {"hwnd": 9, "role": "text", "name": "Row_0", "scrollable": False}
    d._id = lambda i, name, role: 1
    d._checked = lambda i: (rec, {"rect": (10, 20, 110, 40)})
    d.scroll(1, dir="down", n=5)
    assert sent == [("click", 60, 30, 9), ("key", "pgdn", 2, 9)]

    # Scrollable container uses UIA ScrollPattern (NoAmount=2 horiz, LargeIncrement=3 down)
    scrolled = []
    rec["scrollable"] = True
    d._ctl = lambda r: SimpleNamespace(GetScrollPattern=lambda: SimpleNamespace(
        VerticallyScrollable=True, Scroll=lambda h_amt, v_amt, waitTime: scrolled.append((h_amt, v_amt))))
    sent.clear()
    d.scroll(1, dir="down", n=3)
    assert scrolled == [(2, 3)] and sent == []


def test_multi_doc_chromium_picks_active_tab_and_wakes_empty_active_doc():
    from winhands import tree, uia
    stale = n("document", "Instagram", rect=(0, 0, 1920, 877), children=[n("button", "Like")])
    active_empty = n("document", "Power Apps", rect=(0, 144, 1920, 1021), children=[])
    win = n("window", "Power Apps - Brave", rect=(0, 0, 1920, 1080), children=[stale, active_empty])
    assert tree._active_doc(win) is active_empty
    assert winhands.tree._needs_wake(win) is True                    # empty active doc must wake despite populated stale tab

    active_loaded = n("document", "Power Apps", rect=(0, 144, 1920, 1021), children=[n("button", "Apps")])
    win2 = n("window", "Power Apps - Brave", rect=(0, 0, 1920, 1080), children=[stale, active_loaded])
    assert tree._active_doc(win2) is active_loaded
    assert winhands.tree._needs_wake(win2) is False
    trimmed = winhands.tree.trim_browser_chrome(win2)
    doc_names = [c["name"] for c in trimmed["children"] if c["role"] == "document"]
    assert doc_names == ["Power Apps"]                     # inactive tab's stale document omitted from render


def test_click_prefers_zero_steal_vclick_on_chromium_tree_item_and_select_on_win32(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    selected, vclicks = [], []
    cls = ["Chrome_WidgetWin_1"]
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: cls[0])
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: vclicks.append(a))

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.confirmed = False
    d._reset_wake = lambda h=None: None
    lbl = {"role": "edit", "name": "App", "rect": (2070, 514, 2257, 539)}
    rec = {"hwnd": 9, "role": "tree item", "name": "App", "rect": (2004, 506, 2390, 547),
           "children": [lbl], "invoke": False, "legacy": True, "toggle_ok": False, "sel_ok": True}
    d._id = lambda i, name, role: 546
    d._checked = lambda i: (rec, {"role": "tree item", "name": "App", "enabled": True, "rect": rec["rect"]})
    d._ctl = lambda r: SimpleNamespace(GetSelectionItemPattern=lambda: SimpleNamespace(
        Select=lambda waitTime=0: selected.append(r["name"])))
    # Chromium with valid rect: zero-steal vclick_at on label center (never Select(), which steals foreground)
    d.click(546)
    assert selected == [] and vclicks == [(2163, 526, "left", 1)]
    # Native Win32 / WPF tree item: still uses SelectionItemPattern.Select()
    cls[0] = "SysTreeView32"
    d.click(546)
    assert selected == ["App"] and len(vclicks) == 1


def test_copy_reads_full_monaco_text_and_restores_clipboard(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    clip = ["user_clip"]
    keys, vclicks = [], []
    focused = [False]
    full_formula = "Set(varA; 1);;\n" * 80  # >1000 chars (beyond Monaco's 500-char UIA cap)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(winhands.clipboard, "_clip_set", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: (vclicks.append((x, y)), focused.__setitem__(0, True)))

    def fake_vkey(spec, **kw):
        keys.append(spec)
        if spec == "ctrl+c":
            clip[0] = full_formula

    monkeypatch.setattr(uia.inputs, "vkey", fake_vkey)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._reset_wake = lambda h=None: None
    rec = {"hwnd": 9, "role": "edit", "name": "Campo de edición de fórmula de Power Fx."}
    d._id = lambda i, name, role: 74
    d._checked = lambda i: (rec, {"rect": (300, 260, 1200, 310), "value": full_formula[:500]})
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=focused[0])

    got = d.copy(74)
    assert got == full_formula
    assert clip[0] == "user_clip"          # user's clipboard restored
    assert vclicks == [(750, 285)] and keys == ["ctrl+a", "ctrl+c"]


def test_paste_replace_waits_for_focus_on_chromium(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    events = []
    checks = [0]
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: events.append("click"))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: events.append(spec))
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_set", lambda s: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    class _Ctl:
        @property
        def HasKeyboardFocus(self):
            checks[0] += 1
            if checks[0] >= 2:
                events.append("focused")
                return True
            return False

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    rec = {"hwnd": 9, "role": "edit", "name": "Power Fx"}
    d._id = lambda i, name, role: 74
    d._checked = lambda i: (rec, {"rect": (300, 260, 1200, 310)})
    d._ctl = lambda r: _Ctl()

    d.paste("Navigate(Screen2)", id=74, replace=True)
    assert events == ["click", "focused", "ctrl+a", "backspace", "ctrl+v"]


def _paste_desk(monkeypatch, offer):
    import contextlib
    from winhands import uia
    log = []
    monkeypatch.setattr(winhands.clipboard, "_clip_lock", lambda stop=None: contextlib.nullcontext())
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "user clipboard")
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda text: log.append(("offer", text)) or offer(log))
    monkeypatch.setattr(winhands.clipboard, "_clip_set_transient", lambda text: log.append(("set", text)))
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda snap: log.append(("restore", snap)))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: log.append(("key", spec)))
    monkeypatch.setattr(uia.time, "sleep", lambda s: log.append(("sleep", round(s, 2))) if s >= 0.1 else None)
    d = object.__new__(uia.Desk)
    d.stop, d.lock_window, d._reset_wake = (lambda: None), (lambda h: None), (lambda h: None)
    return d, log


def test_paste_restores_the_users_clipboard_only_after_the_app_read_the_text(monkeypatch):
    class Read:  # a busy background page (Power Apps Studio) reads the clipboard a while after Ctrl+V
        def __init__(self, log):
            self.log, self.waits = log, 0

        def wait(self, timeout):
            self.waits += 1
            if self.waits < 4:
                return False
            self.log.append("app read it")
            return True

    d, log = _paste_desk(monkeypatch, Read)
    d.paste("If(varGuardandoTodo; Collect(colGuardadoTodo; {Value: \"Pelota 0\"}))", hwnd=9)
    assert log == [("offer", "If(varGuardandoTodo; Collect(colGuardadoTodo; {Value: \"Pelota 0\"}))"),
                   ("key", "ctrl+v"), "app read it", ("sleep", 0.12), ("restore", "user clipboard")]


def test_paste_still_gives_the_app_its_time_when_a_clipboard_manager_read_the_text_first(monkeypatch):
    class AlreadyRead:  # a clipboard manager rendered the offer before Ctrl+V was even sent
        def __init__(self, log):
            pass

        def wait(self, timeout):
            return True

    d, log = _paste_desk(monkeypatch, AlreadyRead)
    d.paste("Navigate(Screen2)", hwnd=9)
    assert log == [("offer", "Navigate(Screen2)"), ("key", "ctrl+v"), ("sleep", 0.12),
                   ("restore", "user clipboard")]


def test_paste_without_a_clipboard_owner_keeps_the_timed_paste(monkeypatch):
    d, log = _paste_desk(monkeypatch, lambda log: None)
    d.paste("Navigate(Screen2)", hwnd=9)
    assert log == [("offer", "Navigate(Screen2)"), ("set", "Navigate(Screen2)"), ("key", "ctrl+v"),
                   ("sleep", 0.12), ("restore", "user clipboard")]


def test_paste_offer_renders_the_text_only_when_an_app_reads_the_clipboard():
    from winhands import uia

    with winhands.clipboard._clip_lock(timeout=3.0):
        orig = winhands.clipboard._clip_save()
        try:
            read = winhands.clipboard._clip_offer("Set(varGuardandoTodo; false)")
            assert read is not None and not read.is_set()          # only a promise so far
            assert winhands.clipboard._clip_get() == "Set(varGuardandoTodo; false)"  # reading it renders the real text...
            assert read.is_set()                                    # ...and tells paste() the app got it
            history = winhands.winapi._mu.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
            assert winhands.winapi._mu.IsClipboardFormatAvailable(history)      # still kept out of Win+V history
        finally:
            winhands.clipboard._clip_restore(orig)


def test_paste_offer_survives_a_new_offer_while_it_still_owns_the_clipboard():
    from winhands import uia

    with winhands.clipboard._clip_lock(timeout=3.0):
        orig = winhands.clipboard._clip_save()
        try:
            winhands.clipboard._clip_offer("ONE")                    # the restore after this paste was skipped (clipboard busy)
            read = winhands.clipboard._clip_offer("TWO")
            assert read is not None
            assert winhands.clipboard._clip_get() == "TWO" and read.is_set()
        finally:
            winhands.clipboard._clip_restore(orig)


def test_action_expand_chromium_combo_falls_back_to_sibling_button(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    vclicks = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: vclicks.append((x, y, kw.get("hwnd"))))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    rec = {"hwnd": 9, "role": "combo box", "name": "Propiedad", "rect": (22, 260, 253, 298)}
    sib = {"hwnd": 9, "role": "button", "name": "Open Propiedad", "rect": (257, 266, 283, 292)}
    d.flat = {9: [rec, sib]}
    d._id = lambda i, name, role: 68
    d._checked = lambda i: (rec, {"rect": rec["rect"]})
    pat = SimpleNamespace(Expand=lambda waitTime=0: None, ExpandCollapseState=0)  # stays collapsed
    d._ctl = lambda r: SimpleNamespace(GetExpandCollapsePattern=lambda: pat)

    d.action(68, "expand")
    assert vclicks == [(270, 279, 9)]


def test_in_page_aria_tab_vclicks_without_detaching_while_strip_tab_detaches(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    invoked, vclicks, detached = [], [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi._u32, "IsIconic", lambda h: 0)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: vclicks.append(a))

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.confirmed = False
    d.ghosts = set()
    d._reset_wake = lambda h=None: None
    d._is_strip_tab = staticmethod(lambda h, y0: y0 < 90)
    d.detach_tab = lambda rec, live: detached.append(rec["name"]) or True
    d._ctl = lambda r: SimpleNamespace(GetInvokePattern=lambda: SimpleNamespace(
        Invoke=lambda waitTime=0: invoked.append(r["name"])))

    in_page = {"hwnd": 9, "role": "tab item", "name": "Componentes", "rect": (161, 375, 292, 408),
               "selected": False, "invoke": True, "legacy": False, "toggle_ok": False, "sel_ok": False}
    d._id = lambda i, name, role: 89
    d._checked = lambda i: (in_page, {"role": "tab item", "name": "Componentes", "enabled": True, "rect": in_page["rect"]})
    d.click(89)
    assert detached == [] and invoked == [] and vclicks == [(226, 391, "left", 1)]

    strip = {"hwnd": 9, "role": "tab item", "name": "Power Apps", "rect": (300, 10, 600, 45),
             "selected": False, "invoke": True, "legacy": False, "toggle_ok": False, "sel_ok": False}
    d._checked = lambda i: (strip, {"role": "tab item", "name": "Power Apps", "enabled": True, "rect": strip["rect"]})
    d.click(89)
    assert detached == ["Power Apps"] and len(vclicks) == 1


def test_browser_key_ignores_in_page_aria_tabs(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    clicked = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: clicked.append((x, y)))

    d = object.__new__(uia.Desk)
    d.ghosts = set()
    d._is_strip_tab = staticmethod(lambda h, y0: y0 < 90)
    d._tree = lambda w, ghost: n("window", "Brave", rect=(0, 0, 1920, 1080), children=[
        n("tab item", "Pantallas", rect=(71, 375, 162, 408), selected=True),
        n("tab item", "Componentes", rect=(161, 375, 292, 408), selected=False),
        n("tab item", "Tab 1", rect=(0, 10, 200, 45), selected=True),
        n("tab item", "Tab 2", rect=(200, 10, 400, 45), selected=False),
    ])
    w = SimpleNamespace(NativeWindowHandle=9, ProcessId=123)
    assert d._browser_key(w, "ctrl+tab") is True
    assert clicked == [(300, 27)]          # clicked browser strip Tab 2, NOT in-page Componentes


def test_click_uses_vclick_for_chromium_expand_button_and_expand_pattern_for_win32(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    calls, vclicks = [], []
    cls = ["Chrome_WidgetWin_1"]
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: cls[0])
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: vclicks.append(a))

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.confirmed = False
    d._reset_wake = lambda h=None: None
    rec = {"hwnd": 9, "role": "button", "name": "Open Propiedad", "rect": (257, 266, 283, 292),
           "invoke": False, "legacy": True, "toggle_ok": False, "sel_ok": False, "expand_ok": True}
    d._id = lambda i, name, role: 66
    d._checked = lambda i: (rec, {"role": "button", "name": "Open Propiedad", "enabled": True, "rect": rec["rect"]})
    state = [0]

    class _EP:
        @property
        def ExpandCollapseState(self):
            return state[0]
        def Expand(self, waitTime=0):
            calls.append("expand")
            state[0] = 1
        def Collapse(self, waitTime=0):
            calls.append("collapse")
            state[0] = 0

    ep = _EP()
    d._ctl = lambda r: SimpleNamespace(GetExpandCollapsePattern=lambda: ep)

    # Chromium: zero-steal vclick_at (avoids Chrome_RenderWidgetHostHWND activation on Expand())
    d.click(66)
    assert calls == [] and vclicks == [(270, 279, "left", 1)]
    # Non-Chromium Win32/WPF: still uses ExpandCollapsePattern
    cls[0] = "Button"
    d.click(66)
    d.click(66)
    assert calls == ["expand", "collapse"] and len(vclicks) == 1


def test_action_expand_combo_clicks_sibling_button_without_stealing_focus_and_is_idempotent(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    sib_expanded, vclicks = [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: vclicks.append((a[0], a[1], kw.get("hwnd"))))
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    rec = {"hwnd": 9, "role": "combo box", "name": "Propiedad", "rect": (22, 260, 253, 298)}
    sib = {"hwnd": 9, "role": "button", "name": "Open Propiedad", "rect": (257, 266, 283, 292), "expand_ok": True}
    d.flat = {9: [rec, sib]}
    d._id = lambda i, name, role: 65
    d._checked = lambda i: (rec, {"rect": rec["rect"]})
    cb_pat = SimpleNamespace(Expand=lambda waitTime=0: None, ExpandCollapseState=0)
    sib_pat = SimpleNamespace(Expand=lambda waitTime=0: sib_expanded.append("ok"))
    d._ctl = lambda r: SimpleNamespace(GetExpandCollapsePattern=lambda: sib_pat if r is sib else cb_pat)

    d.action(65, "expand")
    assert sib_expanded == [] and vclicks == [(270, 279, 9)]
    # Already expanded -> idempotent no-op (never collapses by re-clicking!)
    cb_pat.ExpandCollapseState = 1
    d.action(65, "expand")
    assert len(vclicks) == 1


def test_scroll_uses_scrollable_ancestor_when_target_not_scrollable(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    scrolled, keys = [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 999)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **kw: keys.append(a))

    d = object.__new__(uia.Desk)
    anc = {"hwnd": 9, "role": "group", "name": "TreeHost", "rect": (60, 400, 420, 1000), "scrollable": True}
    tree = {"hwnd": 9, "role": "tree", "name": "Tree", "rect": (70, 450, 400, 980), "scrollable": False}
    d.flat = {9: [anc, tree]}
    d._id = lambda i, name, role: 167
    d._checked = lambda i: (tree, {"rect": tree["rect"]})
    sp = SimpleNamespace(VerticallyScrollable=True, Scroll=lambda h, v, waitTime: scrolled.append((h, v)))
    d._ctl = lambda r: SimpleNamespace(GetScrollPattern=lambda: sp if r is anc else None)

    d.scroll(167, dir="down", n=6)
    assert scrolled == [(2, 3), (2, 3)] and keys == []


def test_stale_reason_tolerates_window_relocation_between_ghost_and_screen():
    from winhands.tree import stale_reason
    # Element stayed at window-relative (80, 375) when Brave unghosted from (1919, 0) to (-9, -9)
    rec = {"role": "tab item", "name": "Pantallas", "rect": (1999, 375, 2090, 408), "win_origin": (1919, 0)}
    live_same = {"role": "tab item", "name": "Pantallas", "rect": (71, 366, 162, 399), "win_origin": (-9, -9)}
    live_moved = {"role": "tab item", "name": "Pantallas", "rect": (200, 366, 291, 399), "win_origin": (-9, -9)}
    assert stale_reason(rec, live_same, need_rect=True) is None
    assert stale_reason(rec, live_moved, need_rect=True) == "moved"


def test_ensure_ghost_parks_chromium_at_virtual_edge_and_win32_offscreen(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    pos, attrs = [], []

    def get_wp(h, p):
        p._obj.rcNorm.left, p._obj.rcNorm.top, p._obj.rcNorm.right, p._obj.rcNorm.bottom = 0, 0, 1200, 800
        return 1

    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.parking, "_ghost_edge", lambda w, hp, skip_hwnd=0: (1919, 0))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 1, GetWindowPlacement=get_wp,
        SetWindowPlacement=lambda h, wp: 1, ShowWindow=lambda h, c: 1,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: pos.append((h, x, y, w, hp)) or 1))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(
        DwmSetWindowAttribute=lambda h, attr, val, sz: attrs.append((h, attr, val._obj.value)) or 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.ghosts, d.parker, d.last_ghost_use = {}, None, 0.0
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1" if h == 10 else "Notepad")
    assert d.ensure_ghost(10) is True
    assert d.ensure_ghost(20) is True
    assert pos[0] == (10, 1919, 0, 1600, 1040)          # Chromium at 1px virtual edge
    assert (10, 3, 1) in attrs and (10, 13, 1) not in attrs  # transitions disabled; no cross-process DWMWA_CLOAK
    assert pos[1] == (20, -16000, 0, 1600, 1000)        # Win32 at -16000
    assert (20, 3, 1) in attrs


def test_recover_ghosts_also_restores_edge_parked_chromium(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: False)
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    placed, attrs = [], []

    def rect(h, r):
        if h == 10:
            r._obj.left, r._obj.right = 1919, 3519      # Monitor 1 right edge
        elif h == 12:
            r._obj.left, r._obj.right = -3519, -1919    # Monitor 2 left edge
        else:
            r._obj.left, r._obj.right = 100, 1200       # Normal on-screen window
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, GetWindowRect=rect, ShowWindow=lambda h, c: 1,
        IsIconic=lambda h: 0, IsWindowVisible=lambda h: 1,
        SetWindowPlacement=lambda h, wp: placed.append(h) or 1, SetWindowPos=lambda *a: 1))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(
        DwmSetWindowAttribute=lambda h, attr, val, sz: attrs.append((h, attr, val._obj.value)) or 0))
    monkeypatch.setattr(winhands.parking, "_owned_offscreen", lambda h: [])
    monkeypatch.setattr(winhands.winapi, "_owned", lambda h: [])
    row = [2, 2, 0, 0, 0, 0, 0, 0, 1920, 1040]
    (tmp_path / "ghosts-111.json").write_text(winhands.desk_browser.json.dumps({"10": row, "11": row, "12": row}), encoding="utf-8")
    assert winhands.parking.recover_ghosts() == 2
    assert placed == [10, 12] and (10, 3, 0) in attrs and (12, 3, 0) in attrs


def test_copy_timeout_returns_rec_value_without_keyerror_and_retries_2px_monaco(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    clicks, clip = [], ["user_prev"]
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(winhands.clipboard, "_clip_set", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: clicks.append((x, y)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **kw: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    rec = {"hwnd": 9, "role": "edit", "name": "Power Fx", "value": "RGBA(0;0;0;0)", "rect": (467, 260, 1798, 262)}
    d._id = lambda i, name, role: 72
    d._checked = lambda i: (rec, {"role": "edit", "name": "Power Fx", "rect": rec["rect"]})
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=False)
    d._wait_focus = lambda r, timeout=0.45: len(clicks) >= 2  # fails 1st click on 2px strip, succeeds on y0+14 retry

    # Clipboard never changes from sentinel -> falls back to rec["value"] cleanly (never KeyError on live["value"])
    ticks = iter([0.0, 0.0, 1.0])
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks, 2.0))
    assert d.copy(72) == "RGBA(0;0;0;0)"
    assert clip[0] == "user_prev"
    assert clicks == [(1132, 261), (1132, 274)]


def test_action_expand_and_collapse_chromium_tree_item_uses_aria_label_and_arrows(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    vclicks, vkeys = [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: vclicks.append((x, y)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: vkeys.append(spec))
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    # Expanded tree item whose rect spans all children (y=591..1949), with edit label at row 1 (y=599..624)
    lbl = {"role": "edit", "name": "ScreenList", "rect": (2070, 599, 2257, 624)}
    rec = {"hwnd": 9, "role": "tree item", "name": "ScreenList", "rect": (2004, 591, 2390, 1949),
           "win_origin": (1919, 0), "children": [lbl]}
    d._id = lambda i, name, role: 874
    d._checked = lambda i: (rec, {"rect": rec["rect"], "win_origin": (1919, 0)})
    ep_noop = SimpleNamespace(Expand=lambda waitTime=0: None, Collapse=lambda waitTime=0: None, ExpandCollapseState=1)
    d._ctl = lambda r: SimpleNamespace(GetExpandCollapsePattern=lambda: ep_noop)

    d.action(874, "collapse")
    assert vclicks == [(2163, 611)] and vkeys == ["left"]  # clicked label center, NOT y=1270 or behind nav rail!
    ep_noop.ExpandCollapseState = 0
    d.action(874, "expand")
    assert vclicks == [(2163, 611), (2163, 611)] and vkeys == ["left", "right"]
    # Already collapsed -> idempotent no-op
    d.action(874, "collapse")
    assert len(vkeys) == 2


def test_row_center_tracks_inner_tree_scroll_and_window_relocation():
    from winhands.uia import Desk
    lbl = {"role": "edit", "name": "GroupMantenimiento", "rect": (2100, 1158, 2322, 1184)}
    rec = {"role": "tree item", "name": "GroupMantenimiento", "rect": (2004, 1150, 2390, 1190),
           "win_origin": (1919, 0), "children": [lbl]}
    # Inner tree scrolled up by 200px (win_origin unchanged!): row center must follow live["rect"][1]
    live_scrolled = {"rect": (2004, 950, 2390, 990), "win_origin": (1919, 0)}
    assert Desk._row_center(rec, live_scrolled) == (2211, 971)
    # Window relocated from ghost (1919,0) to screen (-9,-9): row center tracks both dx and dy
    live_moved = {"rect": (76, 1141, 462, 1181), "win_origin": (-9, -9)}
    assert Desk._row_center(rec, live_moved) == (283, 1162)


def test_copy_retries_once_when_cold_monaco_only_copies_single_line(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    clip = ["user_clip"]
    copy_n = [0]
    full_formula = "Set(varUsuario; MyProfile());;\n" + ("Set(x; 1);;\n" * 60)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(winhands.clipboard, "_clip_set", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def fake_vkey(spec, **kw):
        if spec == "ctrl+c":
            copy_n[0] += 1
            clip[0] = "Set(varUsuario; MyProfile());;\r\n" if copy_n[0] == 1 else full_formula

    monkeypatch.setattr(uia.inputs, "vkey", fake_vkey)
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    rec = {"hwnd": 9, "role": "edit", "name": "Power Fx", "value": full_formula[:500], "rect": (467, 260, 1798, 262)}
    d._id = lambda i, name, role: 72
    d._checked = lambda i: (rec, {"role": "edit", "name": "Power Fx", "rect": rec["rect"]})
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=True)

    assert d.copy(72) == full_formula
    assert copy_n[0] == 2 and clip[0] == "user_clip"


def test_focus_guard_ignores_synthetic_foreground_and_preexisting_second_browser(monkeypatch):
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    monkeypatch.setattr(g._event.__globals__["winapi"]._u32, "GetForegroundWindow", lambda: 77, raising=False)
    # Synthetic EVENT_SYSTEM_FOREGROUND from Chromium WM_ACTIVATE while real foreground is still user 77 -> ignored!
    g._event(None, 0x0003, 9, 0, 0, 0, 0)
    assert gave == [] and g.user == 77

    # User clicks a pre-existing second Brave window (same PID as driven window 9, present in d.before) -> follow, don't fight!
    from types import SimpleNamespace
    g2, gave2 = _guard(monkeypatch, fg_user=77, idle=0.1)
    g2.desk = SimpleNamespace(ghosts={9: object()}, detached={}, win=None, before={9, 12})
    monkeypatch.setattr("winhands.winapi._pid", lambda h: 555 if h in (9, 12) else h)
    monkeypatch.setattr("winhands.parking._user_window", lambda h: True)
    g2.check(12)
    assert gave2 == [] and g2.user == 12


def test_ghost_edge_falls_back_to_monitor2_when_monitor1_fullscreen_covered(monkeypatch):
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    # Monitor 1 right edge covered (e.g. fullscreen video), Monitor 2 left edge uncovered -> park at Mon2 left edge
    monkeypatch.setattr(winhands.winapi, "_rect_covered", lambda box, target_hwnd=0: box[0] >= 0)
    assert winhands.parking._ghost_edge(1600, 1040) == (-3519, 0)
    # Neither covered -> default Monitor 1 right edge
    monkeypatch.setattr(winhands.winapi, "_rect_covered", lambda box, target_hwnd=0: False)
    assert winhands.parking._ghost_edge(1600, 1040) == (1919, 0)


def test_is_occluded_detects_borderless_fullscreen_over_maximized_window_via_dwm_bounds(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [50, 9])  # fullscreen video 50 above maximized Brave 9
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")

    def fake_wrect(h, r):
        box = (0, 0, 1920, 1080) if h == 50 else (-9, -9, 1929, 1029)
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = box
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 77, IsIconic=lambda h: 0, GetWindowLongW=lambda h, idx: 0,
        GetWindowRect=fake_wrect))

    def fake_frame(h, r):
        box = (0, 0, 1920, 1080) if h == 50 else (0, 0, 1920, 1020)  # DWM frame excludes -9 shadow on Mon2
        r.left, r.top, r.right, r.bottom = box
        return True

    monkeypatch.setattr(winhands.winapi, "_frame_rect", fake_frame)
    assert winhands.winapi._is_occluded(9, ghost=False) is True


def test_clip_y_detects_tree_item_scrolled_above_parent_group_viewport(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    scrolled = []
    # Reproduce exact Power Apps Studio scrolled-down layout:
    # group "Pantallas" stays fixed at y=407..1032, while tree translates up to y=142..646
    # and ScreenList's header sits at y=227..260 (overlapping "Atrás" toolbar at y=211..252!).
    lbl = {"role": "edit", "name": "ScreenList", "rect": (110, 235, 362, 260), "children": []}
    sl = {"hwnd": 9, "role": "tree item", "name": "ScreenList", "rect": (44, 227, 430, 1585), "children": [lbl]}
    tree = {"hwnd": 9, "role": "tree", "name": "Vista de árbol", "rect": (44, 142, 430, 646), "children": [sl]}
    grp = {"hwnd": 9, "role": "group", "name": "Pantallas", "rect": (70, 407, 420, 1032), "children": [tree]}
    win = {"hwnd": 9, "role": "window", "name": "Brave", "rect": (0, 0, 1920, 1040), "children": [grp]}

    uia.Desk._annotate_clip(win)
    assert tree["clip_y"] == (407, 1032) and sl["clip_y"] == (407, 1032)

    d = object.__new__(uia.Desk)
    d._ctl = lambda r: SimpleNamespace(GetScrollItemPattern=lambda: SimpleNamespace(
        ScrollIntoView=lambda waitTime=0.5: scrolled.append(r["name"])))
    d._live = lambda r: {"rect": (44, 591, 430, 1949)}
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    live_after = d._scroll_if_clipped(sl, {"rect": sl["rect"]}, 247)
    assert scrolled == ["ScreenList"] and live_after["rect"] == (44, 591, 430, 1949)


def test_chat_guard_ignores_foreground_discord_during_background_brave_enter(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import uia
    sent = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: sent.append(("vkey", spec)))
    monkeypatch.setattr(uia.inputs, "press", lambda spec, *a, **kw: sent.append(("press", spec)))

    d = object.__new__(uia.Desk)
    d.confirmed = False
    d.target_closed = lambda: False  # its window number is made up
    d.win = SimpleNamespace(NativeWindowHandle=9, Name="LinkedIn - Brave", ProcessId=1)
    d._nodes_now = lambda h: []
    d.resolve = lambda target=None: d.win
    d._front = lambda w=None: None
    d._browser_key = lambda w, s, t=1: False
    d._reset_wake = lambda h=None: None
    d.foreground_info = lambda: {"title": "general - Discord", "hwnd": 77, "exe": "Discord.exe"}

    # Background Enter to Brave MUST NOT be blocked by Discord in foreground!
    d.key("enter")
    assert sent == [("vkey", "enter")]
    # Real foreground Enter MUST still be blocked by Discord in foreground!
    with pytest.raises(winhands.common.GuardBlocked):
        d.key("enter", real=True)
    # Background Enter to WhatsApp Web tab MUST still be blocked!
    d.win = SimpleNamespace(NativeWindowHandle=9, Name="WhatsApp - Brave", ProcessId=1)
    with pytest.raises(winhands.common.GuardBlocked):
        d.key("enter")


def test_tree_recovers_from_comerror_via_resilient_shallow_walk(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    class COMError(Exception):
        pass

    class _Kids:
        def __init__(self, items):
            self._items = items
            self.Length = len(items)
        def GetElement(self, i):
            return self._items[i]

    class _Elem:
        def __init__(self, name, role_id=50000, kids=(), fail_subtree=False, fail_always=False):
            self.CachedName = name
            self.CachedControlType = role_id
            self.CachedBoundingRectangle = SimpleNamespace(left=0, top=0, right=1000, bottom=800)
            self.CachedHasKeyboardFocus = False
            self.CachedIsEnabled = True
            self.CachedClassName = "Chrome_WidgetWin_1"
            self._kids = kids
            self._fail_subtree = fail_subtree
            self._fail_always = fail_always
        def GetCachedPropertyValue(self, pid):
            return False
        def GetCachedChildren(self):
            return _Kids(self._kids)
        def BuildUpdatedCache(self, cr):
            if self._fail_always or (self._fail_subtree and cr == "SUBTREE"):
                raise COMError(-2147467259, "E_FAIL")
            return self

    good_btn = _Elem("Guardar", role_id=50000)
    hung_tab = _Elem("HungTab", role_id=50030, fail_always=True)
    root = _Elem("Power Apps - Chrome", role_id=50032, kids=(hung_tab, good_btn), fail_subtree=True)

    d = object.__new__(uia.Desk)
    d.ghosts = {}
    d.cr, d.cr_ghost = "SUBTREE", "SUBTREE"
    d.cr_step, d.cr_ghost_step = "STEP", "STEP"
    d.auto = None
    d.ct = {50000: "ButtonControl", 50030: "DocumentControl", 50032: "WindowControl"}
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    tree = d._tree(SimpleNamespace(NativeWindowHandle=9, Element=root))
    names = [x["name"] for x in winhands.tree.flatten(tree)]
    assert "Power Apps - Chrome" in names and "Guardar" in names and "HungTab" not in names


def test_ensure_ready_flushes_dirty_occluded_chromium_before_screenshot(monkeypatch):
    from winhands import uia
    pulsed = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.ghosts = {}
    d._occ_dirty = {9}
    d.ensure_ghost = lambda h: False
    d._pulse_wake = lambda h, hold=0.14: pulsed.append(h)

    d.ensure_ready(9)
    assert pulsed == [9] and 9 not in d._occ_dirty
    d.ensure_ready(9)  # clean now: no redundant pulse
    assert pulsed == [9]


def test_focus_guard_discards_fake_active_when_user_switches_away(monkeypatch):
    from winhands import uia
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    g.prev = 9
    uia.inputs.fake_active.add(9)
    g.check(78)  # user switched from 9 to 78
    assert 9 not in uia.inputs.fake_active and g.user == 78 and gave == []


def test_scroll_chromium_virtualized_tree_uses_scroll_into_view(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    scrolled_items, keys = [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 999)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **kw: keys.append(a))

    d = object.__new__(uia.Desk)
    tree = {"hwnd": 9, "role": "tree", "name": "Vista de árbol", "rect": (70, 500, 400, 1000), "scrollable": False}
    it_vis = {"hwnd": 9, "role": "tree item", "name": "App", "rect": (75, 510, 390, 550)}
    it_off = {"hwnd": 9, "role": "tree item", "name": "GroupPresupuesto", "rect": (75, 1060, 390, 1100)}
    d.flat = {9: [tree, it_vis, it_off]}
    d._id = lambda i, name, role: 167
    d._checked = lambda i: (tree, {"rect": tree["rect"]})
    d._ctl = lambda r: SimpleNamespace(
        GetScrollItemPattern=lambda: SimpleNamespace(ScrollIntoView=lambda waitTime: scrolled_items.append(r["name"])))

    d.scroll(167, dir="down", n=3)
    assert scrolled_items == ["GroupPresupuesto"] and keys == []


def test_focus_guard_adopts_next_user_window_after_minimizing_watched_target(monkeypatch):
    g, gave = _guard(monkeypatch, fg_user=9, idle=0.1)  # user was watching driven window 9
    g.target = 9
    g.hwnds = set()
    minimized = []
    g.on_minimize = minimized.append
    monkeypatch.setattr(g._min_event.__globals__["winapi"]._u32, "GetForegroundWindow", lambda: 9, raising=False)
    g._min_event(None, 0x0016, 9, 0, 0, 0, 0)           # user hits minimize on Brave while watching it
    assert minimized == [9] and 9 in g.hwnds and g.user == 0
    g.check(77)                                         # Windows focuses user's PowerPoint/game 77 next
    assert g.user == 77 and gave == []                  # guard adopted 77 and stays armed!


def test_clip_save_restore_preserves_multiformat_binary_and_text():
    import ctypes
    from winhands import uia

    with winhands.clipboard._clip_lock(timeout=3.0):
        orig = winhands.clipboard._clip_save()
        try:
            custom_fmt = winhands.winapi._mu.RegisterClipboardFormatW("WinhandsTestCustomFormat")
            assert custom_fmt >= 0xC000
            dib_bytes = b"\x28\x00\x00\x00FAKE_DIB_IMAGE_PAYLOAD_0123456789"
            custom_bytes = b"\x89PNG\r\n\x1a\nWINHANDS_MULTI_FORMAT_TEST"
            text_bytes = ("original multi-format text\x00").encode("utf-16-le")

            assert winhands.clipboard._open_clip()
            try:
                winhands.winapi._mu.EmptyClipboard()
                assert winhands.clipboard._clip_put_bytes(13, text_bytes)
                assert winhands.clipboard._clip_put_bytes(8, dib_bytes)           # CF_DIB (screenshot bitmap)
                assert winhands.clipboard._clip_put_bytes(custom_fmt, custom_bytes)
            finally:
                winhands.winapi._mu.CloseClipboard()

            snap = winhands.clipboard._clip_save()
            fmts = dict(snap)
            assert 13 in fmts and 8 in fmts and custom_fmt in fmts
            assert fmts[8] == dib_bytes and fmts[custom_fmt] == custom_bytes

            # Transient write overwrites clipboard and attaches Win+V history exclusion flags
            winhands.clipboard._clip_set_transient("temporary Power Fx formula")
            assert winhands.clipboard._clip_get() == "temporary Power Fx formula"
            excl_fmt = winhands.winapi._mu.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
            assert winhands.winapi._mu.IsClipboardFormatAvailable(excl_fmt)

            # Restore brings back text, DIB screenshot, and custom binary format byte-for-byte
            winhands.clipboard._clip_restore(snap)
            assert winhands.clipboard._clip_get() == "original multi-format text"
            assert winhands.clipboard._open_clip()
            try:
                h_dib = winhands.winapi._mu.GetClipboardData(8)
                h_cus = winhands.winapi._mu.GetClipboardData(custom_fmt)
                assert h_dib and h_cus
                p_dib = winhands.winapi._mk.GlobalLock(h_dib)
                p_cus = winhands.winapi._mk.GlobalLock(h_cus)
                try:
                    assert ctypes.string_at(p_dib, len(dib_bytes)) == dib_bytes
                    assert ctypes.string_at(p_cus, len(custom_bytes)) == custom_bytes
                finally:
                    winhands.winapi._mk.GlobalUnlock(h_dib)
                    winhands.winapi._mk.GlobalUnlock(h_cus)
            finally:
                winhands.winapi._mu.CloseClipboard()

            # Empty clipboard is also preserved as genuinely empty (not left with transient text)
            assert winhands.clipboard._open_clip()
            try:
                winhands.winapi._mu.EmptyClipboard()
            finally:
                winhands.winapi._mu.CloseClipboard()
            empty_snap = winhands.clipboard._clip_save()
            assert empty_snap == []
            winhands.clipboard._clip_set_transient("should disappear")
            assert winhands.clipboard._clip_get() == "should disappear"
            winhands.clipboard._clip_restore(empty_snap)
            assert winhands.clipboard._clip_get() is None
        finally:
            winhands.clipboard._clip_restore(orig)


def test_window_locks_serialize_timeout_and_crash_recover_across_processes(tmp_path):
    import os, subprocess, sys, time
    import pytest
    from winhands import uia

    prefix = f"Local\\winhands-test-{os.getpid()}-{time.monotonic_ns()}"
    hwnd_busy = 77001
    hwnd_crash = 77002

    py = getattr(sys, "_base_executable", sys.executable) or sys.executable
    env = {**os.environ, "PYTHONPATH": str(winhands.winapi.pathlib.Path(uia.__file__).resolve().parents[1])}
    # 1. Real cross-process serialization + WindowBusy timeout
    holder_code = (
        "import os, time; from winhands.locking import WindowLocks\n"
        f"wl = WindowLocks(lock_dir={str(tmp_path)!r}, prefix={prefix!r})\n"
        f"wl.acquire({hwnd_busy}, timeout=2.0)\n"
        "print(f'HELD {os.getpid()}', flush=True)\n"
        "time.sleep(0.55)\n"
        "wl.release_run(clear_claims=True)\n"
        "print('RELEASED', flush=True)\n"
    )
    proc = subprocess.Popen([py, "-c", holder_code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        line = proc.stdout.readline().strip()
        assert line.startswith("HELD ")
        child_pid = int(line.split()[1])
        wl = winhands.locking.WindowLocks(lock_dir=tmp_path, prefix=prefix)
        claim = wl.other_active(hwnd_busy)
        assert claim is not None and claim["pid"] == child_pid and claim["state"] == "busy"

        with pytest.raises(winhands.common.WindowBusy) as exc:
            wl.acquire(hwnd_busy, timeout=0.12)
        assert f"pid={child_pid}" in str(exc.value)

        # Waiting longer succeeds cleanly once child releases
        t0 = time.monotonic()
        notice = wl.acquire(hwnd_busy, timeout=3.0)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.15 and notice is not None and f"pid={child_pid}" in notice
        wl.release_run(clear_claims=True)
    finally:
        proc.wait(timeout=5)

    # 2. Abrupt crash (TerminateProcess / kill) while a waiter is blocked auto-recovers via WAIT_ABANDONED
    import threading
    crash_code = (
        "import os, time; from winhands.locking import WindowLocks\n"
        f"wl = WindowLocks(lock_dir={str(tmp_path)!r}, prefix={prefix!r})\n"
        f"wl.acquire({hwnd_crash}, timeout=2.0)\n"
        "print(f'LOCKED {os.getpid()}', flush=True)\n"
        "time.sleep(30)\n"
    )
    victim = subprocess.Popen([py, "-c", crash_code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        line = victim.stdout.readline().strip()
        assert line.startswith("LOCKED ")
        # Start a waiter thread so the kernel mutex stays open when victim crashes -> WAIT_ABANDONED!
        got = {}
        wl2 = winhands.locking.WindowLocks(lock_dir=tmp_path, prefix=prefix)

        def _waiter():
            t0 = time.monotonic()
            got["notice"] = wl2.acquire(hwnd_crash, timeout=3.0)
            got["elapsed"] = time.monotonic() - t0
            got["claim"] = wl2.read_claim(hwnd_crash, ignore_self=False)
            wl2.release_run(clear_claims=True)

        th = threading.Thread(target=_waiter)
        th.start()
        time.sleep(0.12)
        victim.kill()
        victim.wait(timeout=5)
        th.join(timeout=3.0)
        assert not th.is_alive()
        assert got["elapsed"] < 1.5
        assert got["notice"] is not None and "abandoned" in got["notice"].lower()
        assert got["claim"]["pid"] == os.getpid()
        assert not (tmp_path / f"hwnd-{hwnd_crash}.json").exists()
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=5)

    # 3. Dead-PID stale lease file (holder exited earlier) is pruned automatically by read_claim()
    dead_file = tmp_path / "hwnd-77003.json"
    dead_file.write_text('{"pid": 999999, "hwnd": 77003, "state": "busy", "ts": 1000000000}', encoding="utf-8")
    wl3 = winhands.locking.WindowLocks(lock_dir=tmp_path, prefix=prefix)
    assert wl3.read_claim(77003) is None
    assert not dead_file.exists()


def test_clip_lock_blocks_and_releases_across_processes():
    import os, subprocess, sys, time
    import pytest
    from winhands import uia

    py = getattr(sys, "_base_executable", sys.executable) or sys.executable
    env = {**os.environ, "PYTHONPATH": str(winhands.winapi.pathlib.Path(uia.__file__).resolve().parents[1])}
    mname = f"Local\\winhands-clip-test-{os.getpid()}-{time.monotonic_ns()}"
    code = (
        "import time\n"
        "from winhands.clipboard import _clip_lock\n"
        f"with _clip_lock(timeout=2.0, name={mname!r}):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(0.45)\n"
    )
    p = subprocess.Popen([py, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert p.stdout.readline().strip() == "LOCKED"
        with pytest.raises(winhands.common.WindowBusy):
            with winhands.clipboard._clip_lock(timeout=0.1, name=mname):
                pass
        with winhands.clipboard._clip_lock(timeout=2.0, name=mname):
            pass
    finally:
        p.wait(timeout=5)


def test_window_locks_windows_tag_observe_notice_and_unghost_protection(tmp_path, monkeypatch):
    import json, time
    from types import SimpleNamespace
    from winhands import uia

    peer_pid = 424242
    (tmp_path / "hwnd-42.json").write_text(json.dumps({
        "pid": peer_pid, "hwnd": 42, "state": "idle", "ts": time.time() - 2.0, "title": "Power Apps - Brave"
    }), encoding="utf-8")
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: pid == peer_pid)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 99)
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Power Apps - Brave")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 77, IsWindow=lambda h: 1, IsIconic=lambda h: 0, IsZoomed=lambda h: 1,
        ShowWindow=lambda h, c: calls.append(("show", h, c)),
        SetWindowPlacement=lambda h, p: calls.append(("wp", h)),
    ))
    calls = []

    d = object.__new__(uia.Desk)
    d.locks = winhands.locking.WindowLocks(lock_dir=tmp_path, prefix=f"Local\\winhands-ut-{time.monotonic_ns()}")
    d.ghosts = {}
    d.last = {}
    d.canvas = {}
    d.reg = winhands.tree.Registry()
    d.check_ghosts = lambda: None
    w = SimpleNamespace(NativeWindowHandle=42, Name="Power Apps - Brave",
                        BoundingRectangle=SimpleNamespace(left=0, top=0, right=1600, bottom=900))
    d._wins = lambda: {42: w}
    d.resolve = lambda target=None: (d.lock_window(42), w)[1]
    root_node = {"rid": (1,), "role": "window", "name": "Power Apps - Brave", "value": "",
                 "rect": (0, 0, 1600, 900), "focused": False, "enabled": True, "selected": None,
                 "checked": None, "expanded": None, "settable": False, "scrollable": False,
                 "invoke": False, "sel_ok": False, "toggle_ok": False, "expand_ok": False,
                 "legacy": False, "cls": "Chrome_WidgetWin_1", "el": None, "children": []}

    def snap_42(win):
        d.reg.assign(win.NativeWindowHandle, [root_node])
        return [root_node], [root_node]

    d._snap = snap_42

    # windows() flags the peer session clearly
    listing = d.windows()
    assert f"[in use by pid={peer_pid}]" in listing

    # unghost(minimize=True) MUST NOT minimize a window another live winhands session claims
    d.ghosts[42] = winhands.winapi._WP()
    d.unghost(42, minimize=True)
    assert calls == [] and 42 not in d.ghosts
    # unghost(minimize=False) (user summon) still restores immediately
    d.ghosts[42] = winhands.winapi._WP()
    d.unghost(42, minimize=False)
    assert ("wp", 42) in calls

    # observe() surfaces the one-shot coordination note once, then owns the lock cleanly
    out1 = d.observe(42)["text"]
    assert f"note: window hwnd=42 was used" in out1 and f"pid={peer_pid}" in out1
    out2 = d.observe(42)["text"]
    assert "note: window hwnd=42 was used" not in out2
    d.unlock_windows(clear_claims=True)


def test_a_slow_disk_is_not_reported_as_waiting_for_another_session(tmp_path, monkeypatch):
    """The lease is written after the lock is taken: how long that takes is not a wait."""
    import json, time
    from winhands import uia

    (tmp_path / "hwnd-42.json").write_text(json.dumps({"pid": 424242, "hwnd": 42, "state": "idle", "ts": time.time() - 2,
                                                       "title": "Brave"}), encoding="utf-8")
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: True)
    locks = winhands.locking.WindowLocks(lock_dir=tmp_path, prefix=f"Local\\winhands-ut-{time.monotonic_ns()}")
    write = locks._write_claim
    monkeypatch.setattr(locks, "_write_claim", lambda *a, **k: (time.sleep(0.08), write(*a, **k)))
    try:
        assert "was used" in locks.acquire(42)
    finally:
        locks.release_run(clear_claims=True)


def test_after_action_skips_duplicate_snapshot_when_observe_ran_after_last_action(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    snaps, sleeps = [], []
    w = SimpleNamespace(NativeWindowHandle=10, Name="Brave", ProcessId=1)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [10])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Brave")
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: False)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, GetForegroundWindow=lambda: 77,
                                                     GetAncestor=lambda h, f: h))
    monkeypatch.setattr(uia.time, "sleep", lambda s: sleeps.append(s))

    d = object.__new__(uia.Desk)
    d.win = w
    d.ghosts = {}
    d.hidden = set()
    d.before = {10}
    d.last = {}
    d.canvas = {}
    d.reg = winhands.tree.Registry()
    d.done_flag = False
    d.check_ghosts = lambda: None
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: w if h == 10 else None)
    d.resolve = lambda target=None: w
    btns = [{"rid": (i + 2,), "role": "button", "name": f"Btn{i}", "value": "",
             "rect": (10 + i * 90, 10, 80 + i * 90, 40), "focused": False, "enabled": True, "selected": None,
             "checked": None, "expanded": None, "settable": False, "scrollable": False, "invoke": True,
             "sel_ok": False, "toggle_ok": False, "expand_ok": False, "legacy": False, "cls": "", "el": None,
             "children": []} for i in range(6)]
    root = {**btns[0], "rid": (1,), "role": "window", "name": "Brave", "rect": (0, 0, 1200, 800), "children": btns}

    def fake_snap(win):
        snaps.append(win.NativeWindowHandle)
        flat = [root, *btns]
        d.reg.assign(win.NativeWindowHandle, flat)
        return [root], flat

    d._snap = fake_snap

    # Case 1: click -> observe() -> after_action() skips duplicate UIA walk + sleep!
    d.mark()
    d.acted = True
    d.observe()
    assert d.canvas[10] is False and len(snaps) == 1
    out = d.after_action()
    assert len(snaps) == 1 and sleeps == [] and "(already observed in run)" in out

    # Case 2: subsequent UI action invalidates _fresh_obs -> after_action() DOES run diff!
    d.acted = True
    out2 = d.after_action()
    assert len(snaps) == 3 and sleeps == [0.05, 0.25] and "(no change)" in out2  # nothing yet: one more look

    # Case 3: a brand-new modal file picker appears after observe() -> after_action() STILL switches to it!
    picker = SimpleNamespace(NativeWindowHandle=20, Name="Abrir", ProcessId=1)
    d.mark()
    d.acted = True
    d.observe()
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [10, 20])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Abrir" if h == 20 else "Brave")
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: h == 20)
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: picker if h == 20 else w)
    d.resolve = lambda target=None: d.win
    out3 = d.after_action()
    assert d.win is picker and "Abrir" in out3


def test_focus_edit_clicks_below_the_strip_of_a_code_editor_that_already_has_the_focus(monkeypatch):
    """Power Apps Studio: a click on the 2 px strip of the focused formula bar gives the focus to the property box
    beside it, and the focus read right after the click is still the old one: set_value() could not replace it."""
    import pytest
    from types import SimpleNamespace
    from winhands import uia
    clicks, focused = [], [True]
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: clicks.append((x, y)))
    d = object.__new__(uia.Desk)
    d._ctl = lambda rec: SimpleNamespace(HasKeyboardFocus=focused[0])
    d._wait_focus = lambda rec, timeout=0.45: True
    d._scroll_if_clipped = lambda rec, live, cy, force=False: live
    strip = {"hwnd": 9, "role": "edit", "rect": (476, 260, 1797, 262)}
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is True
    dot = {"hwnd": 9, "role": "edit", "rect": (100, 300, 101, 301)}  # a visually hidden input is not an editor
    assert d._focus_edit(dot, {"rect": dot["rect"]}, 9) is True
    half_hidden = {"hwnd": 9, "role": "edit", "rect": (100, 200, 500, 232)}  # a plain field, now under a sticky header
    assert d._focus_edit(half_hidden, {"rect": (100, 200, 500, 204)}, 9) is True
    assert d._focus_edit({**half_hidden, "rect": (100, 200, 500, 207)}, {"rect": (100, 200, 500, 207)}, 9) is True
    assert clicks == [(1136, 274), (100, 300), (300, 202), (300, 203)]
    clicks.clear()
    focused[0] = False  # maybe a plain field with 2 px in view: below it there can be a button
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is True
    assert clicks == [(1136, 261)]
    clicks.clear()
    focused[0] = True
    slider = {**strip, "role": "slider"}  # thin by design, not a text field
    assert d._focus_edit(slider, {"rect": strip["rect"]}, 9) is True
    wrap, below = {"role": "combo box", "rect": (470, 255, 1800, 290)}, {"role": "button", "rect": (476, 265, 1797, 290)}
    d.flat = {9: [strip, wrap]}  # what holds the strip itself is not below it
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is True
    assert clicks == [(1136, 261), (1136, 274)]
    # A control right there: no click at all. On it, it would be pressed; on the strip, the focus would be lost
    moved = {"rect": (476, 360, 1797, 362)}  # a banner pushed the page down since the snapshot
    for other in (below, {**below, "role": "tab item"}, {**below, "rect": (476, 261, 1797, 290)},  # 1 px over it
                  {**below, "role": "image"}, {**below, "role": "group", "invoke": True}):
        d.flat = {9: [strip, other]}
        assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is True
        assert d._focus_edit(strip, moved, 9) is True
    d.flat = {9: [strip, {**below, "rect": (476, 365, 1797, 390)}]}  # a fixed panel: the page moved, it did not
    assert d._focus_edit(strip, moved, 9) is True
    assert len(clicks) == 2
    d.flat = {9: [strip, below]}
    with pytest.raises(winhands.common.FocusFailed, match="nothing was clicked"):  # click() must not pass for done
        d._require_focus(strip, {"rect": strip["rect"]}, 9, True)
    assert len(clicks) == 2
    d.flat = {9: [strip, {**below, "rect": (1000, 265, 1200, 290)}]}  # only its middle is taken: click beside it
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is True  # only to type: a click there moves the cursor
    assert len(clicks) == 2
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9, True) is True
    d.flat = {9: [strip, {**below, "rect": (900, 265, 1000, 290)}]}
    narrower = {"rect": (476, 260, 1397, 262)}  # its middle is over the button now
    assert d._focus_edit(strip, narrower, 9, True) is True
    assert clicks[2:] == [(806, 274), (706, 274)]
    clicks[:] = clicks[:2]
    reads = iter([True, False, True])  # the first read was the old focus: it is focused like any field without it
    d._ctl = lambda rec: SimpleNamespace(HasKeyboardFocus=next(reads))
    d.flat = {9: [strip, below]}
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is True
    assert clicks[2:] == [(1136, 261)]
    clicks[:] = clicks[:2]
    reads = iter([True, False, False, False])
    d._wait_focus = lambda rec, timeout=0.45: True  # the old focus, read right after each click
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is False
    assert clicks[2:] == [(1136, 261), (1136, 261)]  # the retry does not press the button either
    reads = iter([True, False])  # the click gave the focus to something else, and the read right after it is old
    d.flat = {9: [strip]}
    d._wait_focus = lambda rec, timeout=0.45: timeout == 0.45
    assert d._focus_edit(strip, {"rect": strip["rect"]}, 9) is False


def test_a_page_that_goes_blank_again_with_the_same_title_is_woken_again(monkeypatch):
    from winhands import uia
    now, pulses = [100.0], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Power Apps Studio")
    monkeypatch.setattr(winhands.desk_tree, "_needs_wake", lambda tree: tree == "blank")
    monkeypatch.setattr(uia, "_needs_wake", lambda tree: tree == "blank")
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    d = object.__new__(uia.Desk)
    d._pulse_wake = lambda h, hold=0.14: pulses.append(now[0])
    assert d._wake_page(-9, "blank") is True
    now[0] = 110.0
    assert d._wake_page(-9, "blank") is False  # never filled in: a real canvas app is not pulsed again and again
    assert d._wake_page(-9, "page") is False
    now[0] = 120.0
    assert d._wake_page(-9, "blank") is True
    assert pulses == [100.0, 120.0]
    for t in range(121, 135):  # content that comes and goes (an ad, an embedded canvas) does not pulse every time
        now[0] = float(t)
        assert d._wake_page(-9, "page") is False
        assert d._wake_page(-9, "blank") is False
    now[0] = 135.0
    assert d._wake_page(-9, "blank") is True


def test_snap_remembers_that_the_pulse_filled_the_page_so_it_can_be_woken_again(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    now, pulses = [100.0], []
    page = {"rid": 1, "role": "window", "name": "", "rect": (0, 0, 100, 100), "children": []}
    trees = iter(["blank", page, "blank", page])
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Power Apps Studio")
    monkeypatch.setattr(winhands.desk_tree, "_needs_wake", lambda tree: tree == "blank")
    monkeypatch.setattr(uia, "_needs_wake", lambda tree: tree == "blank")
    monkeypatch.setattr(winhands.desk_tree, "_top_docs", lambda tree: [])
    monkeypatch.setattr(winhands.desk_browser, "_top_docs", lambda tree: [])
    monkeypatch.setattr(winhands.desk_tree, "flatten", lambda tree: [])
    monkeypatch.setattr(winhands.desk_browser, "flatten", lambda tree: [])
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    d = object.__new__(uia.Desk)
    d.reg, d.flat = winhands.tree.Registry(), {}
    d.ensure_ghost = d._is_ghost = lambda h: False
    d._popups = lambda w: []
    d._tree = lambda w, g: next(trees)
    d._pulse_wake = lambda h, **kw: pulses.append(now[0])
    d._snap(SimpleNamespace(NativeWindowHandle=-9))
    now[0] = 120.0  # blank again, and no snapshot in between saw the page filled
    d._snap(SimpleNamespace(NativeWindowHandle=-9))
    assert pulses == [100.0, 120.0]


def test_focus_edit_wakes_occluded_chromium_and_rearms_active_on_retry(monkeypatch):
    from winhands import uia
    events = []
    attempts = [0]
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia.inputs, "fake_active", {9})
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: events.append(("click", x, y, 9 in uia.inputs.fake_active)))

    d = object.__new__(uia.Desk)
    d.ghosts = {}
    d._pulse_wake = lambda h, hold=0.14: events.append(("pulse", h))

    def fake_wait_focus(rec, timeout=0.45):
        attempts[0] += 1
        return attempts[0] >= 2  # first click fails (HIDDEN->OCCLUDED tab), retry succeeds after pulse + re-arm!

    d._wait_focus = fake_wait_focus
    rec = {"hwnd": 9, "rect": (100, 200, 300, 260)}
    assert d._focus_edit(rec, {"rect": rec["rect"]}, 9) is True
    assert events == [("click", 200, 230, True), ("pulse", 9), ("click", 200, 230, False)]


def test_app_handles_transient_single_instance_window_without_comerror(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    class FakeCOMError(Exception):
        pass

    class TransientWin:
        NativeWindowHandle = 9999
        ProcessId = 2
        alive = True
        @property
        def Name(self):
            if not self.alive:
                raise FakeCOMError(-2147220991, "Event could not invoke any subscribers")
            return "Sin título - Brave"

    existing = SimpleNamespace(NativeWindowHandle=1509376, Name="SoloTodo - Brave", ProcessId=1)
    tw = TransientWin()
    tw.alive = False  # appears only after _spawn()
    calls = [0]

    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [1509376, 9999] if tw.alive else [1509376])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "SoloTodo - Brave" if h == 1509376 else "")
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: True)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 5178978,
        IsWindow=lambda h: 1 if (h == 1509376 or (h == 9999 and tw.alive)) else 0,
    ))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.win = existing
    d.hidden = set()
    d.deny = []
    d.stop = lambda: None
    d._spawn = lambda cmd, show=None: setattr(tw, "alive", True)
    d._usable = lambda w: True
    d._wins = lambda: ({1509376: existing, 9999: tw} if tw.alive else {1509376: existing})

    def keep_front(fg0, h, before=()):
        calls[0] += 1
        tw.alive = False  # transient window hands off URLs to existing Brave and closes!
        return " (opened behind the user's window: work on it in the background)"

    d._keep_front = keep_front
    out = d.app('brave.exe "https://example.com"', timeout=0.5)
    assert d.win is existing and "SoloTodo - Brave" in out and "handed off" in out

    # windows() also skips transient windows that raise COMError on Name
    d.ghosts = {}
    d.check_ghosts = lambda: None
    d._wins = lambda: {9999: tw, 1509376: SimpleNamespace(
        NativeWindowHandle=1509376, Name="SoloTodo - Brave",
        BoundingRectangle=SimpleNamespace(left=0, top=0, right=1200, bottom=800))}
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 5178978, IsIconic=lambda h: 0, IsZoomed=lambda h: 1))
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    listing = d.windows()
    assert "hwnd=1509376" in listing and "hwnd=9999" not in listing


def test_slot_behind_never_promotes_non_topmost_window_behind_topmost_peer(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    calls = []
    ex_map = {9: 0x200100, 77: 0x40118, 50: 0x100}  # 77 (Velox) has WS_EX_TOPMOST (0x8); 9 & 50 do not
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1,
        GetWindowLongW=lambda h, idx: ex_map.get(h, 0),
        SetWindowPos=lambda h, after, x, y, w, hp, fl: calls.append((h, after, fl)) or 1,
    ))
    # Slotting non-topmost 9 behind topmost 77 MUST use HWND_NOTOPMOST (-2), NEVER 77!
    winhands.winapi._slot_behind(9, 77, 0, 0, 0, 0, 0x0013)
    # Slotting non-topmost 9 behind normal non-topmost 50 keeps after=50
    winhands.winapi._slot_behind(9, 50, 0, 0, 0, 0, 0x0013)
    assert calls == [(9, -2, 0x0013), (9, 50, 0x0013)]


def test_focus_guard_yields_to_user_after_done_even_without_taskbar_cursor(monkeypatch):
    import time
    from types import SimpleNamespace
    from winhands import uia

    # Post-done grace tail (until != inf, window already released from ghosts): active user clicking Brave MUST NOT be fought
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    g.until = time.monotonic() + 1.5
    g.hwnds = {9}
    g.desk = SimpleNamespace(ghosts={}, detached={}, win=None, before={9})
    monkeypatch.setattr(g, "_picked", lambda prev: False)  # simulates cursor already moved off Win11 taskbar
    g.check(9)
    assert gave == [] and g.user == 9 and 9 not in g.hwnds

    # While idle during post-done tail, an unsolicited Chromium self-activation is STILL blocked!
    g2, gave2 = _guard(monkeypatch, fg_user=77, idle=2.0)
    g2.until = time.monotonic() + 1.5
    g2.hwnds = {9}
    g2.desk = SimpleNamespace(ghosts={}, detached={}, win=None, before={9})
    monkeypatch.setattr(g2, "_picked", lambda prev: False)
    g2.check(9)
    assert gave2 == [77]


def test_minimize_does_not_cloak_and_unghost_clears_cloak(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    dwm_calls = []
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(
        DwmSetWindowAttribute=lambda h, attr, ptr, sz: dwm_calls.append((h, attr, ptr._obj.value)) or 0
    ))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 0, IsZoomed=lambda h: 1,
        GetWindowPlacement=lambda h, p: 1, SetWindowPlacement=lambda h, p: 1,
        ShowWindow=lambda h, c: 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts = {}
    d._internal_min = {}
    d.parked = {}
    w = SimpleNamespace(NativeWindowHandle=9, Name="Brave")
    d.resolve = lambda target=None: w
    d.ensure_ghost = lambda h: True
    d.minimize(9)
    assert (9, 13, 1) not in dwm_calls  # NEVER cloak the user's browser window!
    dwm_calls.clear()
    d.unghost(9, minimize=True)
    assert (9, 3, 0) in dwm_calls and (9, 13, 0) in dwm_calls


def test_ensure_ghost_shields_occluded_chromium_and_restores_behind_foreground(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    placements, swp, slotted, parked_start = [], [], [], []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 123)
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_rect_covered", lambda box, target_hwnd=0: False)
    monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda h, after, *a: slotted.append((h, after, a)))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (-9, -9, 1929, 1029)
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 0, IsZoomed=lambda h: 1,
        GetForegroundWindow=lambda: 77, GetWindowRect=fake_wrect,
        GetWindowPlacement=lambda h, p: 1,
        SetWindowPlacement=lambda h, p: placements.append((h, p._obj.showCmd, p._obj.rcNorm.left)) or 1,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: swp.append((h, after, x, y, w, hp, fl)) or 1,
        GetWindowLongW=lambda h, idx: 0, SetWindowLongW=lambda h, idx, v: 0,
        ShowWindow=lambda h, c: 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts = {}
    d._occluded_ghosts = set()
    d._occluded_rects = {}
    d.parked = {}
    d.parker = SimpleNamespace(start=lambda: parked_start.append("start"), stop=lambda: parked_start.append("stop"))

    assert d.ensure_ghost(9) is True
    assert 9 in d.ghosts and 9 in d._occluded_ghosts
    assert parked_start == ["start"]
    assert placements[-1][1] == 4  # SW_SHOWNOACTIVATE (never minimized!)
    assert swp[-1][:3] == (9, 1, 1919)

    # On done() (minimize=True), occlusion-shielded browser is restored BEHIND foreground 77, NOT minimized!
    d.unghost(9, minimize=True)
    assert 9 not in d.ghosts and 9 not in d._occluded_ghosts
    assert placements[-1][1] == 4  # SW_SHOWNOACTIVATE (not SW_SHOWMINNOACTIVE 7!)
    assert slotted and slotted[-1][:2] == (9, 77)


def test_ghost_edge_falls_back_to_bottom_aligned_strip_for_small_popup(monkeypatch):
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    # Maximized windows on both monitors cover y=0..1029, leaving y=1030..1080 uncovered behind taskbar
    monkeypatch.setattr(winhands.winapi, "_rect_covered", lambda box, target_hwnd=0: box[3] <= 1029)
    # 700px-tall popup: top-aligned (0..700) is covered on both edges -> bottom-aligned (380..1080) is uncovered!
    assert winhands.parking._ghost_edge(900, 700) == (1919, 380)


def test_needs_wake_detects_blank_browser_without_document():
    from winhands import uia
    # Occluded F5 reload leaves only Brave chrome/address bar/tabs with ZERO document node
    blank_reload = n("window", "Meta Business Suite - Brave", children=[
        n("edit", "Barra de direcciones y de búsqueda"),
        n("tab item", "Meta Business Suite"),
    ])
    assert winhands.tree._needs_wake(blank_reload) is True
    loaded = n("window", "Meta Business Suite - Brave", children=[
        n("edit", "Barra de direcciones y de búsqueda"),
        n("document", "Meta Business Suite", children=[n("button", "Create reel")]),
    ])
    assert winhands.tree._needs_wake(loaded) is False
    win32_app = n("window", "Notepad", children=[n("button", "Archivo")])
    assert winhands.tree._needs_wake(win32_app) is False


def test_focus_guard_tracks_mid_run_win_blocks_dialog_steal_and_reveals_on_cover_min(monkeypatch):
    import time
    from types import SimpleNamespace
    from winhands import uia

    g, gave = _guard(monkeypatch, fg_user=77, idle=0.1)
    g.hwnds = set()  # window 9 was NOT targeted yet when FOCUS.arm() ran!
    d = object.__new__(uia.Desk)
    d.ghosts, d.detached, d.before = {}, {}, set()
    d._driven_hwnds = set()
    d._dialog_owners = {}
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 77, raising=False)
    d.win = SimpleNamespace(NativeWindowHandle=9)  # targeted mid-run!
    g.desk = d
    assert 9 in g._live_hwnds()

    # Modal #32770 file picker (10, owned by 9) pops up during grace window while user moves mouse (idle=0.1)
    g.until = time.monotonic() + 30.0
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "#32770" if h == 10 else "Chrome_WidgetWin_1")
    g.check(10)
    assert gave == [77]  # MUST give focus back to Velox (77), never yield to a #32770 dialog!

    # When user minimizes covering window 77, on_reveal fires!
    revealed = []
    g.on_reveal = revealed.append
    g._min_event(None, 0x0016, 77, 0, 0, 0, 0)
    assert revealed == [77]


def test_dialog_close_restores_owner_window_instead_of_foreground(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    brave = SimpleNamespace(NativeWindowHandle=329678, Name="Meta Business Suite - Brave")
    dlg = SimpleNamespace(NativeWindowHandle=6752078, Name="business.facebook.com desea abrir")
    alive_set = {329678}  # dialog 6752078 just closed; owner 329678 is still alive!
    observed = []

    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [198144, 329678])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Meta Business Suite - Brave" if h == 329678 else "Velox")
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: False)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1 if h in alive_set else 0,
        GetForegroundWindow=lambda: 198144,
        GetAncestor=lambda h, f: 329678 if h == 6752078 else h,
    ))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.acted, d.hidden, d.before = True, set(), {198144, 329678}
    d.ghosts, d.canvas = {}, {}
    d._dialog_owners = {6752078: 329678}
    d.check_ghosts = lambda: None
    d._alive = lambda w: bool(w and w.NativeWindowHandle in alive_set)
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: brave if h == 329678 else None)
    d.win = dlg
    d.observe = lambda target=None, mode="tree": (observed.append(d.win.NativeWindowHandle), {"text": f"win {d.win.NativeWindowHandle}"})[1]

    out = d.after_action()
    assert d.win is brave and observed == [329678] and "329678" in out


def test_action_scroll_into_view_uses_get_pattern_fallback_on_edit_control():
    from types import SimpleNamespace
    from winhands import uia

    called = []
    # Real uiautomation.EditControl has NO GetScrollItemPattern method — only GetPattern(10017)!
    edit_ctl = SimpleNamespace(
        GetPattern=lambda pid: SimpleNamespace(ScrollIntoView=lambda waitTime: called.append(pid)) if pid == 10017 else None
    )
    d = object.__new__(uia.Desk)
    d._id = lambda i, name, role: 765
    d._checked = lambda i: ({"hwnd": 9, "role": "edit", "name": "Describe your reel"}, {"rect": (10, 900, 500, 960)})
    d._ctl = lambda rec: edit_ctl
    d._reset_wake = lambda h=None: None

    d.action(765, "scroll_into_view")
    assert called == [10017]


def test_type_on_chromium_uses_focus_edit_and_paste_for_emojis_and_long_captions(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    events = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "notify_move", lambda x, y: None)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: events.append(("vtext", s, hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda s, hwnd=None: events.append(("vkey", s, hwnd)))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    rec = {"hwnd": 9, "role": "edit", "name": "Describe your reel", "settable": True}
    d._id = lambda i, name, role: 469
    d._checked = lambda i: (rec, {"rect": (100, 300, 500, 360)})
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._chat_guard = lambda w, **k: None
    d._reset_wake = lambda h=None: None
    d._focus_edit = lambda r, lv, h, click=False: events.append(("focus_edit", h)) or True
    d.paste = lambda text, hwnd=None: events.append(("paste", text, hwnd))

    # Emoji / rich caption -> _focus_edit + atomic paste (never splits emojis into broken UTF-16 surrogates!)
    d.type("Tu gato te vigila 🚿🐱", id=469)
    assert events == [("focus_edit", 9), ("paste", "Tu gato te vigila 🚿🐱", 9)]

    # Short ASCII value (e.g. time spinner / date input) -> _focus_edit + vtext
    events.clear()
    d.type("12/9/2026", id=469, enter=True)
    assert events == [("focus_edit", 9), ("vtext", "12/9/2026", 9), ("vkey", "enter", 9)]


def test_guards_allow_chat_file_dialog_enter_and_publish_labeled_edit_click(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import uia

    sent = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vkey", lambda s, **kw: sent.append(("vkey", s)))
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, *a, **kw: sent.append(("vclick", x, y)))
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")

    # 1) Enter in #32770 file picker titled "web.whatsapp.com desea abrir" MUST NOT raise GuardBlocked!
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "#32770" if h == 6752078 else "Chrome_WidgetWin_1")
    d = object.__new__(uia.Desk)
    d.confirmed = False
    d.stop = lambda: None
    d.ghosts = {}
    d.target_closed = lambda: False  # its window number is made up
    d.win = SimpleNamespace(NativeWindowHandle=6752078, Name="web.whatsapp.com desea abrir", ProcessId=1)
    d.resolve = lambda target=None: d.win
    d._browser_key = lambda w, s, t=1: False
    d._reset_wake = lambda h=None: None
    d.key("enter")
    assert sent == [("vkey", "enter")]

    # 2) Clicking an EDIT labeled "...publish..." MUST NOT raise GuardBlocked, while clicking a BUTTON "Publish" STILL DOES!
    sent.clear()
    edit_rec = {"hwnd": 9, "role": "edit", "name": "Select a future date and time to publish your video at. Date picker", "rect": (10, 20, 210, 50)}
    btn_rec = {"hwnd": 9, "role": "button", "name": "Publish", "rect": (10, 20, 210, 50)}
    d._id = lambda i, name, role: i
    d._checked = lambda i: ((edit_rec, {"role": edit_rec["role"], "name": edit_rec["name"], "rect": edit_rec["rect"]})
                            if i == 1 else (btn_rec, {"role": btn_rec["role"], "name": btn_rec["name"], "rect": btn_rec["rect"]}))
    d._scroll_if_clipped = lambda rec, live, cy: live
    d.click(1)
    assert sent == [("vclick", 110, 35)]
    with pytest.raises(winhands.common.GuardBlocked):
        d.click(2)


def test_resolve_app_cmd_uses_windows_app_paths_registry(monkeypatch, tmp_path):
    from winhands import uia

    fake_brave = tmp_path / "brave.exe"
    fake_brave.write_bytes(b"")
    monkeypatch.setattr(winhands.desk_apps.shutil, "which", lambda exe: None)

    class FakeKey:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class FakeWinreg:
        HKEY_CURRENT_USER = 1
        HKEY_LOCAL_MACHINE = 2
        def OpenKey(self, root, path):
            if root == 2 and path.endswith(r"App Paths\brave.exe"):
                return FakeKey()
            raise OSError("not found")
        def QueryValueEx(self, k, name):
            return (str(fake_brave), 1)

    monkeypatch.setattr(winhands.desk_apps, "winreg", FakeWinreg())
    resolved = uia.Desk._resolve_app_cmd("brave.exe https://business.facebook.com/latest/home")
    assert resolved == f'"{fake_brave}" https://business.facebook.com/latest/home'


def test_desktop_upload_clicks_fills_edit_submits_and_restores_parent(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia

    sample = tmp_path / "reel.mp4"
    sample.write_bytes(b"mp4")
    dlg_open = [False]
    typed, submitted = [], []
    brave = SimpleNamespace(NativeWindowHandle=329678, Name="Meta Business Suite - Brave")

    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [460938, 329678] if dlg_open[0] else [329678])
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "#32770" if h == 460938 else "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 100)
    monkeypatch.setattr(winhands.winapi, "_dialog_of", lambda h: 460938 if (h == 329678 and dlg_open[0]) else 0)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1 if (h == 329678 or (h == 460938 and dlg_open[0])) else 0,
        GetAncestor=lambda h, f: 329678 if h == 460938 else h,
        GetForegroundWindow=lambda: 198144,
    ))
    monkeypatch.setattr(uia.inputs, "_u32", SimpleNamespace(SendMessageTimeoutW=lambda *a: 1))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: typed.append((s, hwnd)))
    monkeypatch.setattr(uia.inputs, "_dialog_default", lambda dh: (submitted.append(dh), dlg_open.__setitem__(0, False)))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.ghosts = {329678: object()}
    d.parker = SimpleNamespace(start=lambda: None)
    d._park_dialog = lambda dh: None
    d._reset_wake = lambda h=None: None
    d.ensure_ghost = lambda h: True
    d._id = lambda i, name, role: 464
    d._rec = lambda i: {"hwnd": 329678, "role": "button", "name": "Add Video"}
    d.click = lambda i: dlg_open.__setitem__(0, True)
    d._find_dialog_edit = lambda dh: 9999 if dh == 460938 else 0
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: brave if h == 329678 else None)

    res = d.upload(str(sample), id=464)
    assert "reel.mp4" in res
    assert typed == [(str(sample.resolve()), 9999)]
    assert submitted == [460938]
    assert d.win is brave


def test_ghost_edge_checks_windows_below_target_union_and_cloaked(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    # Z-order: Velox (fg, #1) -> Brave (#2) -> TextInputHost (#3, full Mon1 [0,0,1920,1080])
    VELOX, BRAVE, TIHOST, CLOAKED, TOP_H, BOT_H = 10, 20, 30, 40, 50, 60
    rects = {
        VELOX: (-9, -9, 1929, 1029),
        BRAVE: (-9, -9, 1929, 1029),
        TIHOST: (0, 0, 1920, 1080),
        CLOAKED: (-1920, 0, 0, 1080),
        TOP_H: (-1920, 0, 0, 540),
        BOT_H: (-1920, 540, 0, 1080),
    }
    tops = [VELOX, BRAVE, TIHOST, CLOAKED]

    def fake_wrect(h, r):
        if h not in rects:
            return 0
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    def fake_dwm_get(h, attr, ptr, sz):
        if attr == 14:
            ptr._obj.value = 2 if h == CLOAKED else 0
            return 0
        return 1

    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: list(tops))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Win")
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmGetWindowAttribute=fake_dwm_get))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsIconic=lambda h: 0, GetWindowLongW=lambda h, idx: 0, GetWindowRect=fake_wrect,
    ))

    # Above Brave (#2), only Velox sits -> y=1029 < 1038, so target_hwnd=BRAVE is False;
    # but target_hwnd=-BRAVE checks ALL other windows (predicting HWND_BOTTOM behind TIHOST) -> True!
    assert winhands.winapi._rect_covered((1919, 0, 1920, 1038), target_hwnd=BRAVE) is False
    assert winhands.winapi._rect_covered((1919, 0, 1920, 1038), target_hwnd=-BRAVE) is True
    # Cloaked window on Monitor 2 is ignored -> _ghost_edge immediately picks Monitor 2 left edge!
    assert winhands.parking._ghost_edge(1938, 1038, skip_hwnd=BRAVE) == (-3857, 0)

    # Vertical union of two stacked windows on Monitor 2 covers (-1920, 0, -1919, 1038)
    tops.extend([TOP_H, BOT_H])
    assert winhands.winapi._rect_covered((-1920, 0, -1919, 1038), target_hwnd=-BRAVE) is True


def test_pick_ghost_slot_falls_back_behind_fg_on_single_monitor(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    VELOX, BRAVE, TIHOST = 10, 20, 30
    rects = {VELOX: (-9, -9, 1929, 1029), BRAVE: (-9, -9, 1929, 1029), TIHOST: (0, 0, 1920, 1080)}

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [VELOX, BRAVE, TIHOST])
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Win")
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace())
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsIconic=lambda h: 0, IsWindowVisible=lambda h: 1, GetWindowLongW=lambda h, idx: 0,
        GetWindowRect=fake_wrect, GetForegroundWindow=lambda: VELOX,
    ))

    # Single-monitor desktop where TextInputHost sits behind maximized Velox:
    # HWND_BOTTOM is covered by TextInputHost, so slot right behind Velox (z_after=VELOX) instead!
    assert winhands.parking._pick_ghost_slot(1938, 1038, h=BRAVE) == (1919, 0, VELOX, True)

    # If foreground itself is true fullscreen [0, 0, 1920, 1080] (game), NEVER slot above it -> uncovered=False
    rects[VELOX] = (0, 0, 1920, 1080)
    assert winhands.parking._pick_ghost_slot(1938, 1038, h=BRAVE)[3] is False


def _single_monitor_desktop(monkeypatch):
    """One 1920x1080 monitor in physical px with its taskbar (work area ends at y=1020), Velox maximized in front
    and Brave (the published Power Apps app) maximized right behind it: every 1px edge below Velox is covered."""
    from types import SimpleNamespace
    from winhands import uia

    ids = dict(TRAY=12, VELOX=11, BRAVE=20, NOTE=30)
    mon = 1
    win = {  # hwnd: (class, ex_style, style, GetWindowRect, zoomed)
        ids["TRAY"]: ("Shell_TrayWnd", 0x88, 0x80000000, (0, 1020, 1920, 1080), 0),
        ids["VELOX"]: ("Tauri Window", 0x100, 0, (-9, -9, 1929, 1029), 1),
        ids["BRAVE"]: ("Chrome_WidgetWin_1", 0x100, 0, (-9, -9, 1929, 1029), 1),
        ids["NOTE"]: ("StickyNote", 0x8, 0, (-50, -50, 300, 300), 0),  # an opaque always-on-top window
    }
    z = [ids["TRAY"], ids["VELOX"], ids["BRAVE"]]

    def wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = win[h][3]
        return 1

    def mon_info(hm, p):
        p._obj.rcMonitor.left, p._obj.rcMonitor.top, p._obj.rcMonitor.right, p._obj.rcMonitor.bottom = 0, 0, 1920, 1080
        p._obj.rcWork.left, p._obj.rcWork.top, p._obj.rcWork.right, p._obj.rcWork.bottom = 0, 0, 1920, 1020
        return 1

    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: win[h][0])
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: list(z))
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace())
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsIconic=lambda h: 0, IsWindowVisible=lambda h: 1, IsZoomed=lambda h: win[h][4],
        GetWindowLongW=lambda h, i: win[h][1] if i == -20 else win[h][2], GetWindowRect=wrect,
        MonitorFromWindow=lambda h, f: mon, MonitorFromRect=lambda pr, f: mon, GetMonitorInfoW=mon_info,
        GetForegroundWindow=lambda: ids["VELOX"],
    ))
    return uia, ids, win, z


def test_ghost_slot_on_one_monitor_under_a_maximized_window_never_promotes_to_topmost(monkeypatch):
    uia, ids, win, z = _single_monitor_desktop(monkeypatch)
    brave = ids["BRAVE"]

    # Below Velox every edge strip is occluded for Chromium (Velox spans the work area, the taskbar the rest).
    for _, _, strip in winhands.parking._ghost_candidates(1920, 1038):
        assert winhands.winapi._rect_covered(strip, target_hwnd=-brave) is True
    # _pick_ghost_slot must NEVER promote a browser to HWND_TOPMOST (z_after=-1): OcclusionKeeper handles
    # single-monitor maximized and fullscreen occlusion without topmost windows or corner pixels.
    _, _, z_after, uncovered = winhands.parking._pick_ghost_slot(1920, 1038, h=brave)
    assert z_after != -1 and uncovered is False
    assert not hasattr(winhands.parking, "_CORNER_GHOSTS")

    # Fullscreen game in front also never promotes to topmost.
    win[ids["VELOX"]] = ("Game", 0x100, 0, (0, 0, 1920, 1080), 0)
    _, _, z_after2, uncovered2 = winhands.parking._pick_ghost_slot(1920, 1038, h=brave)
    assert z_after2 != -1 and uncovered2 is False


def test_occlusion_keeper_keeps_covered_browser_in_place_and_parks_minimized_offscreen(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    swp, placements, parked_ev, occ_ev = [], [], [], []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 123)
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    iconic = set()

    def get_wp(h, p):
        p._obj.flags = 2  # WPF_RESTORETOMAXIMIZED
        p._obj.showCmd = 2 if h in iconic else 3
        p._obj.rcNorm.left, p._obj.rcNorm.top, p._obj.rcNorm.right, p._obj.rcNorm.bottom = (100, 100, 1300, 900)
        return 1

    def fake_mon_info(hm, p):
        p._obj.rcWork.left, p._obj.rcWork.top, p._obj.rcWork.right, p._obj.rcWork.bottom = (0, 0, 1920, 1020)
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 1 if h in iconic else 0, IsZoomed=lambda h: 1,
        GetForegroundWindow=lambda: 77, GetWindowPlacement=get_wp,
        SetWindowPlacement=lambda h, p: placements.append((h, p._obj.showCmd, p._obj.rcNorm.left)) or 1,
        ShowWindow=lambda h, c: 1,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: swp.append((h, after, x, y, w, hp)) or 1,
        MonitorFromRect=lambda pr, f: 1, GetMonitorInfoW=fake_mon_info,
    ))

    class FakeOcc:
        active = False

        def acquire(self, pulse=True, follow_ms=80):
            self.active = True
            occ_ev.append(("acquire", pulse, follow_ms))
            return True

        def poke(self, follow_ms=0):
            occ_ev.append(("poke", follow_ms))
            return self.active

        def release(self):
            self.active = False
            occ_ev.append(("release",))

    d = object.__new__(uia.Desk)
    d.ghosts, d._occluded_ghosts, d._occluded_rects, d._awake_bg, d.parked = {}, set(), {}, set(), {}
    d.parker = SimpleNamespace(start=lambda: parked_ev.append("start"), stop=lambda: parked_ev.append("stop"))
    d.occlusion = FakeOcc()
    d.last_ghost_use = 0.0

    # 1. Covered behind maximized Velox or fullscreen game: parks atomically off-screen with OcclusionKeeper (no flash!)
    assert d.ensure_ghost(9) is True
    assert 9 in d.ghosts and 9 in d._occluded_ghosts and 9 not in d._awake_bg
    assert placements == [] and swp[-1][:4] == (9, 1, -16000, 0)
    assert parked_ev == ["start"]
    assert ("acquire", True, 100) in occ_ev
    d.ghosts.pop(9, None)
    d._occluded_ghosts.discard(9)

    # 2. User minimizes Brave (maximized): un-minimized completely off-screen at (-16000, 0) with work-area size!
    iconic.add(9)
    assert d.ensure_ghost(9) is True
    assert 9 in d.ghosts and 9 not in d._awake_bg
    assert swp[-1] == (9, 1, -16000, 0, 1920, 1020)  # HWND_BOTTOM, completely off-screen, preserves 1920x1020!
    assert occ_ev[-1][0] == "acquire" and occ_ev[-1][1] is True

    # 2b. Non-maximized minimized browser on stacked dual monitors preserves its own rcNorm (never stretches to 2120px)
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, -1080, 2160))
    def get_wp_norm(h, p):
        p._obj.flags = 0
        p._obj.showCmd = 2
        p._obj.rcNorm.left, p._obj.rcNorm.top, p._obj.rcNorm.right, p._obj.rcNorm.bottom = (50, 50, 1050, 730)
        return 1
    monkeypatch.setattr(winhands.winapi._u32, "GetWindowPlacement", get_wp_norm)
    iconic.add(11)
    assert d.ensure_ghost(11) is True
    assert swp[-1] == (11, 1, -16000, 0, 1000, 680)

    # 3. Release ghosts (done() / idle) restores minimized windows and releases OcclusionKeeper!
    d.release_ghosts()
    assert not d.ghosts and not d._awake_bg
    assert d.occlusion.active is False
    assert ("release",) in occ_ev and "stop" in parked_ev


def _dual_monitor_desktop(monkeypatch):
    """Two stacked 1920x1080 monitors in physical px: the primary at (0, 0) with its taskbar (work area ends at
    y=1020) and a second one above it whose own taskbar leaves the work area at y=-48. Chrome is maximized in front
    on the primary, Velox maximized on the top monitor, and Brave (Power Apps Studio) is the window to ghost."""
    from types import SimpleNamespace
    from winhands import uia

    ids = dict(TRAY=12, TRAY2=13, CHROME=10, VELOX=11, BRAVE=20)
    primary, top = 1, 2
    win = {  # hwnd: (class, ex_style, style, GetWindowRect, zoomed, monitor)
        ids["TRAY"]: ("Shell_TrayWnd", 0x88, 0x80000000, (0, 1020, 1920, 1080), 0, primary),
        ids["TRAY2"]: ("Shell_SecondaryTrayWnd", 0x88, 0x80000000, (0, -48, 1920, 0), 0, top),
        ids["CHROME"]: ("Chrome_WidgetWin_1", 0x100, 0, (-9, -9, 1929, 1029), 1, primary),
        ids["VELOX"]: ("Tauri Window", 0x100, 0, (-8, -1088, 1928, -40), 1, top),
        ids["BRAVE"]: ("Chrome_WidgetWin_1", 0x100, 0, (1919, 42, 3839, 1080), 0, primary),
    }
    work = {primary: (0, 0, 1920, 1020), top: (0, -1080, 1920, -48)}
    iconic = set()

    def wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = win[h][3]
        return 1

    def mon_info(hm, p):
        rc = p._obj.rcWork
        rc.left, rc.top, rc.right, rc.bottom = work[hm]
        return 1

    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: win[h][0])
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [ids[k] for k in ("TRAY", "TRAY2", "CHROME", "VELOX", "BRAVE")])
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, -1080, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, -1080, 2160))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace())
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsIconic=lambda h: 1 if h in iconic else 0, IsWindowVisible=lambda h: 1, IsZoomed=lambda h: win[h][4],
        GetWindowLongW=lambda h, i: win[h][1] if i == -20 else win[h][2], GetWindowRect=wrect,
        MonitorFromWindow=lambda h, f: win[h][5], GetMonitorInfoW=mon_info,
        MonitorFromRect=lambda pr, f: primary if pr._obj.top + pr._obj.bottom >= 0 else top,
        GetForegroundWindow=lambda: ids["CHROME"],
    ))
    return uia, ids, iconic


def test_ghost_slot_matches_chromium_occlusion_with_taskbar_and_maximized_windows(monkeypatch):
    uia, ids, _ = _dual_monitor_desktop(monkeypatch)
    brave = ids["BRAVE"]

    # Primary right edge: maximized Chrome spans its work area and Chromium counts the taskbar below it -> occluded,
    # so Blink stops painting and Studio ignores clicks there (the slot winhands used to pick).
    assert winhands.winapi._rect_covered((1919, 42, 1920, 1080), target_hwnd=-brave) is True
    # Top monitor right edge: maximized Velox only spans its work area and the secondary taskbar never occludes.
    assert winhands.winapi._rect_covered((1919, -1080, 1920, -42), target_hwnd=-brave) is False
    assert winhands.parking._pick_ghost_slot(1920, 1038, h=brave) == (1919, -1080, 1, True)


def test_occluder_rect_mirrors_chromium_is_window_visible_and_fully_opaque(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    win = {  # hwnd: (class, ex_style, style)
        1: ("Shell_TrayWnd", 0x88, 0x80000000),           # taskbar: a tool popup that still occludes
        2: ("Shell_SecondaryTrayWnd", 0x88, 0x80000000),  # any other tool window never occludes
        3: ("App", 0x20, 0),                              # WS_EX_TRANSPARENT (click-through overlay)
        4: ("App", 0x80000, 0),                           # layered, opaque (alpha 255)
        5: ("App", 0x80000, 0),                           # layered, alpha 200
        6: ("App", 0x80000, 0),                           # layered with a color key
        7: ("App", 0x80000, 0),                           # layered via UpdateLayeredWindow (no attributes)
        8: ("Popup", 0, 0x80000000),                      # non-Chromium popup
        9: ("Chrome_WidgetWin_1", 0, 0x80000000),         # Chromium/Electron popup window
        10: ("App", 0, 0),                                # cloaked (another virtual desktop)
        11: ("App", 0, 0),                                # complex window region
        12: ("Progman", 0, 0),                            # the desktop
        13: ("App", 0, 0),                                # plain window
    }
    layered = {4: (255, 2), 5: (200, 2), 6: (255, 1)}

    def get_attr(h, key, alpha, flags):
        if h not in layered:
            return 0
        alpha._obj.value, flags._obj.value = layered[h]
        return 1

    def wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (0, 0, 100, 100)
        return 1

    def dwm_get(h, attr, ptr, size):
        ptr._obj.value = 1 if attr == 14 and h == 10 else 0
        return 0

    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: win[h][0])
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmGetWindowAttribute=dwm_get))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsIconic=lambda h: 0, GetWindowLongW=lambda h, i: win[h][1] if i == -20 else win[h][2],
        GetLayeredWindowAttributes=get_attr, GetWindowRgnBox=lambda h, r: 3 if h == 11 else 1, GetWindowRect=wrect,
    ))
    assert {h for h in win if winhands.winapi._occluder_rect(h)} == {1, 4, 9, 13}


def test_window_alpha_is_read_unsigned_on_every_python():
    # wintypes.BYTE is signed before Python 3.12: an opaque window (alpha 255) read as -1.
    import ctypes
    from winhands import overlay, uia

    for get_attr in (winhands.winapi._u32.GetLayeredWindowAttributes, overlay._u.GetLayeredWindowAttributes):
        assert get_attr.argtypes[2] is ctypes.POINTER(ctypes.c_ubyte)


def test_reveal_unoccluded_keeps_maximized_browser_ghosted_while_a_maximized_window_covers_it(monkeypatch):
    uia, ids, iconic = _dual_monitor_desktop(monkeypatch)
    brave, chrome = ids["BRAVE"], ids["CHROME"]
    unghosted = []
    d = object.__new__(uia.Desk)
    d.ghosts = {brave: winhands.winapi._WP(uia.ctypes.sizeof(winhands.winapi._WP), 2, 3)}  # was maximized on the primary
    d._occluded_ghosts = {brave}
    d._occluded_rects = {brave: (-9, -9, 1929, 1029)}
    d._occluded_above = {brave: {ids["TRAY"], ids["TRAY2"], chrome}}
    d.unghost = lambda h, minimize=True, activate=None: unghosted.append(h)

    d.reveal_unoccluded(chrome)
    assert unghosted == []          # Chrome still hides Brave's work area: keep it ghosted (no on/off flicker)
    iconic.add(chrome)              # the user minimizes Chrome: Brave would be seen again
    d.reveal_unoccluded(chrome)
    assert unghosted == [brave]


def test_pulse_wake_on_ghost_relocates_offscreen_without_unghosting(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    swp, unghosted = [], []
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.parking, "_pick_ghost_slot", lambda w, hp, h=0: (-3857, 0, 1, True))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (1919, 0, 3857, 1038)
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetWindowRect=fake_wrect,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: swp.append((h, after, x, y, w, hp)) or 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts = {9: winhands.winapi._WP()}
    d.unghost = lambda *a, **k: unghosted.append(a)

    d._pulse_wake(9)
    assert unghosted == []  # NEVER unghost onto the user's screen during _pulse_wake!
    assert swp == [(9, 1, -3857, 0, 1938, 1038)]


def test_focus_guard_picked_ignores_stationary_cursor_on_taskbar_while_typing(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    cursor = [(500, 1060)]
    lbtn = [0]
    now = [100.0]

    def fake_cursor(pt):
        pt._obj.x, pt._obj.y = cursor[0]
        return 1

    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: h)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "velox.exe")
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Shell_TrayWnd" if h == 5 else "VeloxWin")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, GetCursorPos=fake_cursor,
        WindowFromPoint=lambda pt: 5, GetAsyncKeyState=lambda vk: lbtn[0],
    ))

    g = winhands.focus.FocusGuard(None)
    g._last_cursor = (500, 1060)
    g._cursor_moved = 90.0  # cursor has been sitting motionless on taskbar for 10s while user types
    g._lbtn_t = 90.0

    # User is typing (not clicking taskbar): prev is Velox (10), cursor didn't move, LBUTTON not pressed -> False!
    assert g._picked(10) is False
    # Clicking a taskbar button (LBUTTON pressed) -> True!
    lbtn[0] = 0x8000
    assert g._picked(10) is True
    # Or prev window was taskbar / Alt+Tab switcher -> True!
    lbtn[0] = 0
    g._lbtn_t = 90.0
    assert g._picked(5) is True
    # Or cursor just moved onto the taskbar -> True!
    cursor[0] = (520, 1060)
    assert g._picked(10) is True


def test_wait_for_allows_role_without_name_and_rejects_empty(monkeypatch):
    import pytest
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    calls = []
    d.find = lambda role=None, name=None, raw=False, fresh=False: (calls.append((role, name, raw, fresh)), [169])[1]
    assert d.wait_for(role="document", timeout=1.0) == 169
    assert calls == [("document", None, True, True)]
    with pytest.raises(ValueError):
        d.wait_for(timeout=0.5)


def test_copy_on_document_retries_with_gutter_click_and_never_returns_url(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    clicks, clip_reads = [], [0]
    url = "https://academy.claude.com/collections/build-with-claude"
    rec = {"hwnd": 9, "role": "document", "name": "Claude Academy", "value": url, "rect": (100, 120, 1800, 1000)}
    live = {"role": "document", "name": "Claude Academy", "rect": (100, 120, 1800, 1000)}

    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: clicks.append((x, y, hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, hwnd=None: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: [])
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda p: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_set_transient", lambda t: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    import itertools
    ticks = itertools.count(0.0, 0.2)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks))

    # First _grab_once times out (Translate popup stole keystrokes despite HasKeyboardFocus=True);
    # after gutter click (106, 126), second _grab_once succeeds with real page text!
    def fake_clip_get():
        clip_reads[0] += 1
        return "Full Claude Academy page text" if clicks else None

    monkeypatch.setattr(winhands.clipboard, "_clip_get", fake_clip_get)

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._reset_wake = lambda h=None: None
    d._id = lambda i, name, role: 169
    d._checked = lambda i: (rec, live)
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=True)

    # Works via role="document" without passing id/name!
    assert d.copy(role="document") == "Full Claude Academy page text"
    assert clicks == [(106, 126, 9)]  # top-left gutter, NOT dead-center link!

    # If both grabs still fail on a document node, NEVER fall back to returning its URL!
    clicks.clear()
    ticks2 = itertools.count(0.0, 0.2)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks2))
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: None)
    assert d.copy(169) == ""


def test_rec_rejects_single_char_string_id_with_find_raw_hint():
    import pytest
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.reg = winhands.tree.Registry()
    d.reg.rec[1] = {"hwnd": 9, "role": "window", "name": "Brave"}
    d.reg.current[9] = {1}
    with pytest.raises(winhands.common.StaleTarget, match="raw=True"):
        d._rec("1")


def test_semantic_id_lookup_refreshes_when_cached_element_is_stale():
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.reg = winhands.tree.Registry()
    d.reg.rec[33] = {"hwnd": 9, "role": "document", "name": "Old"}
    d.reg.rec[44] = {"hwnd": 9, "role": "document", "name": "New"}
    calls = []

    def fake_find(role=None, name=None, raw=False, fresh=False):
        calls.append((role, name, fresh))
        return [44] if fresh else [33]

    d.find = fake_find
    d._live = lambda rec: None if rec["name"] == "Old" else {"role": "document", "name": "New", "rect": (0, 0, 100, 100)}
    assert d._id(None, None, "document") == 44
    assert calls == [("document", None, False), ("document", None, True)]


def test_typed_64bit_win32_handles_and_watchdog_without_uiautomation():
    import subprocess
    root = str(pathlib.Path(__file__).resolve().parents[1])
    code = (
        f"import ctypes, sys\n"
        f"sys.path.insert(0, {root!r})\n"
        "import winhands.uia, winhands.watchdog\n"
        "assert 'uiautomation' not in sys.modules\n"
        "assert winhands.winapi._u32 is not ctypes.windll.user32\n"
        "assert winhands.winapi._mk is not ctypes.windll.kernel32\n"
        "for name in ('SetWindowPos', 'ShowWindow', 'IsWindow', 'GetWindowRect', 'GetForegroundWindow',\n"
        "             'GetAncestor', 'PostMessageW', 'MsgWaitForMultipleObjects', 'GetWindowLongW',\n"
        "             'SetWindowLongW', 'IsIconic', 'IsZoomed', 'EnumWindows'):\n"
        "    fn = getattr(winhands.winapi._u32, name)\n"
        "    assert fn.argtypes is not None and fn.restype is not None, name\n"
        "assert winhands.winapi._mk.OpenProcess.argtypes is not None and winhands.winapi._mk.OpenProcess.restype is not None\n"
        "assert winhands.winapi._dwm.DwmSetWindowAttribute.argtypes is not None\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_focus_guard_alttab_and_win_key_summon_ghosted_window_without_fighting(monkeypatch):
    from winhands import uia

    # 1) Quick Alt+Tab to ghosted window 9 while prev is NOT a switcher
    g, gave = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned, vis = [], []
    g.on_summon = summoned.append
    g.on_visibility = vis.append
    keys = {0x12: 0x8001, 0x09: 0x8001}  # VK_MENU + VK_TAB pressed
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: keys.get(vk, 0)
    g.check(9)
    assert gave == [] and summoned == [9] and g.user == 9 and 9 not in g.hwnds and 9 in vis

    # 2) Win+1..9 summon to ghosted window 9
    g2, gave2 = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned2 = []
    g2.on_summon = summoned2.append
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: 0x8001 if vk == 0x5B else 0  # VK_LWIN
    g2.check(9)
    assert gave2 == [] and summoned2 == [9] and g2.user == 9

    # 3) Alt+Esc summon to ghosted window 9
    g3, gave3 = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned3 = []
    g3.on_summon = summoned3.append
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: 0x8001 if vk in (0x12, 0x1B) else 0  # Alt+Esc
    g3.check(9)
    assert gave3 == [] and summoned3 == [9] and g3.user == 9

    # 4) Ordinary typing (no Alt+Tab/Alt+Esc/Win): Brave self-activation STILL blocked!
    g4, gave4 = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned4 = []
    g4.on_summon = summoned4.append
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: 0
    g4.check(9)
    assert gave4 == [77] and summoned4 == [] and g4.user == 77

    # 5) Win+Shift+S (screenshot) and Spanish AltGr+Tab MUST NOT falsely summon Brave!
    g5, gave5 = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned5 = []
    g5.on_summon = summoned5.append
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: 0x8001 if vk in (0x5B, 0x10, 0x53) else 0  # Win+Shift+S
    g5.check(9)
    assert gave5 == [77] and summoned5 == [] and g5.user == 77

    g6, gave6 = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned6 = []
    g6.on_summon = summoned6.append
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: 0x8001 if vk in (0xA5, 0x12, 0x09) else 0  # AltGr + Tab
    g6.check(9)
    assert gave6 == [77] and summoned6 == [] and g6.user == 77

    # 6) Between steps of an active task (done_grace=False, until != inf), non-ghosted Brave self-activating
    #    while user is active in Velox MUST be pushed back (only done_grace=True hands over post-done!).
    g7, gave7 = _guard(monkeypatch, fg_user=77, idle=0.05)
    summoned7 = []
    g7.on_summon = summoned7.append
    g7.desk.ghosts.clear()
    g7.until = uia.time.monotonic() + 30.0
    g7.done_grace = False
    winhands.winapi._u32.GetAsyncKeyState = lambda vk: 0
    g7.check(9)
    assert gave7 == [77] and summoned7 == [] and g7.user == 77

    g7.done_grace = True  # After done(), user bringing up released window is respected
    g7.check(9)
    assert summoned7 == [9] and g7.user == 9


def test_node_walk_and_wait_for_survive_transient_com_error(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    class COMError(Exception):
        pass

    class FlakyEl:
        @property
        def CachedBoundingRectangle(self): raise COMError("event could not invoke any subscribers")
        @property
        def CachedControlType(self): raise COMError("event could not invoke any subscribers")
        @property
        def CachedName(self): raise COMError("event could not invoke any subscribers")
        @property
        def CachedHasKeyboardFocus(self): raise COMError("event could not invoke any subscribers")
        @property
        def CachedIsEnabled(self): raise COMError("event could not invoke any subscribers")
        def GetCachedPropertyValue(self, pid): raise COMError("gone")
        def GetCachedChildren(self): raise COMError("gone")

    d = object.__new__(uia.Desk)
    d.ct = {50004: "EditControl"}
    d.stop = lambda: None
    # _node and _walk must degrade gracefully on transient COMError instead of crashing
    node = d._walk(FlakyEl())
    assert node["role"] == "custom" and node["rect"] == (0, 0, 0, 0) and node["children"] == []

    # wait_for retries on transient COMError instead of aborting the whole run
    calls = [0]
    def flaky_find(role=None, name=None, raw=False, fresh=False):
        calls[0] += 1
        if calls[0] == 1:
            raise COMError("Un evento no pudo invocar a ninguno de los subscriptores")
        return [42]

    d.find = flaky_find
    d.win = None
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    assert d.wait_for("Buscar un chat", role="edit", timeout=2.0) == 42
    assert calls[0] == 2


def test_wait_for_role_edit_skips_browser_address_bar_when_name_omitted(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.reg = winhands.tree.Registry()
    d.reg.rec[10] = {"hwnd": 9, "role": "edit", "name": "Barra de direcciones y de búsqueda"}
    d.reg.rec[20] = {"hwnd": 9, "role": "edit", "name": "Buscar o empezar un chat nuevo"}
    d.win = SimpleNamespace(NativeWindowHandle=9)
    d._alive = lambda w: True
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 123)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    polls = [0]
    def fake_find(role=None, name=None, raw=False, fresh=False):
        polls[0] += 1
        return [10] if polls[0] == 1 else [10, 20]
    d.find = fake_find
    # Must skip address bar (10) on poll 1 and return in-page edit (20) on poll 2!
    assert d.wait_for(role="edit", timeout=2.0) == 20
    assert polls[0] == 2
    # Explicit name matching address bar still works
    d.find = lambda role=None, name=None, raw=False, fresh=False: [10]
    assert d.wait_for(name="direcciones", role="edit", timeout=1.0) == 10


def test_browser_key_ctrl_t_detaches_new_tab_in_background(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    d, w, clicks = _browser_desk(monkeypatch)
    d.auto = SimpleNamespace()  # non-None to enable real-browser detach check
    d.detached = {}
    d.ghosts = {}
    detached_calls = []
    d.detach_tab = lambda rec, live: (detached_calls.append(rec["name"]), True)[1]
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 777)  # Brave (9) is in background!
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    trees = [
        {"role": "window", "name": "Brave", "rect": (0, 0, 800, 600), "children": [
            {"role": "tab item", "name": "Velox", "rect": (50, 10, 150, 30), "selected": True, "children": []},
            {"role": "button", "name": "Nueva pestaña", "rect": (400, 10, 440, 30), "children": []},
        ]},
        {"role": "window", "name": "Brave", "rect": (0, 0, 800, 600), "children": [
            {"role": "tab item", "name": "Velox", "rect": (50, 10, 150, 30), "selected": False, "children": []},
            {"role": "tab item", "name": "Nueva pestaña", "rect": (160, 10, 300, 30), "selected": True, "children": []},
            {"role": "button", "name": "Nueva pestaña", "rect": (400, 10, 440, 30), "children": []},
        ]},
    ]
    idx = [0]
    d._tree = lambda win, ghost=False: trees[min(idx[0], len(trees) - 1)]
    orig_vclick = uia.inputs.vclick_at
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: (clicks.append((x, y)), idx.__setitem__(0, 1)))
    assert d._browser_key(w, "ctrl+t") is True
    assert detached_calls == ["Nueva pestaña"]


def test_address_bar_type_retries_paste_and_enter_when_cold_tab_drops_them(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.acted = False
    d._reset_wake = lambda h=None: None
    d._id = lambda i, n, r: 10
    rec = {"hwnd": 9, "role": "edit", "name": "Barra de direcciones y de búsqueda", "settable": True}
    live = {"rect": (100, 40, 600, 68), "role": "edit"}
    d._checked = lambda i: (rec, live)
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._chat_guard = lambda *a, **k: None
    d._focus_edit = lambda r, lv, h, click=False: True
    d._wait_focus = lambda r, timeout=0.4: True
    events = []  # 1st paste dropped -> retry vtext -> 1st enter swallowed -> retry enter
    ctl = SimpleNamespace(
        HasKeyboardFocus=True,
        GetValuePattern=lambda: SimpleNamespace(Value="".join(e[1] for e in events if e[0] == "vtext")),
    )
    d._ctl = lambda r: ctl
    d.stop = lambda: None
    d.paste = lambda text, hwnd=None: events.append(("paste", text))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "notify_move", lambda x, y: None)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: events.append(("vclick", hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, hwnd=None: events.append(("vkey", spec)))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: events.append(("vtext", s)))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d.type("https://web.whatsapp.com", id=10, enter=True)
    assert ("paste", "https://web.whatsapp.com") in events
    assert ("vtext", "https://web.whatsapp.com") in events
    assert events.count(("vkey", "enter")) == 2


def test_unghost_minimize_true_always_slots_behind_even_if_window_stole_focus(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    slotted, placements = [], []
    monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda *a: slotted.append(a))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1,
        GetForegroundWindow=lambda: 9,  # Brave momentarily stole focus right before done()!
        GetWindowLongW=lambda h, i: 0,
        SetWindowLongW=lambda h, i, v: 0,
        SetWindowPlacement=lambda h, p: placements.append((h, p._obj.showCmd)) or 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts = {9: winhands.winapi._WP(uia.ctypes.sizeof(winhands.winapi._WP), 2, 3)}
    d._occluded_ghosts = {9}
    d._occluded_rects = {9: (0, 0, 1920, 1040)}
    d._occluded_above = {9: {77}}
    d.parked = {}
    d.unghost(9, minimize=True)
    assert slotted, "done()/release_ghosts() MUST still slot behind even if h transiently stole focus!"
    assert placements == [(9, 4)]  # SW_SHOWNOACTIVATE, NEVER SW_SHOWMAXIMIZED (3)!


def test_reveal_unoccluded_ignores_window_originally_behind_browser_and_movesize_hook(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    VELOX, BRAVE, SPOTIFY = 10, 20, 30
    rects = {
        VELOX: (0, 0, 1920, 1080),
        BRAVE: (0, 0, 1920, 1080),
        SPOTIFY: (0, 0, 1920, 1080),  # originally BEHIND Brave!
    }
    z_order = [VELOX, BRAVE, SPOTIFY]
    iconic = set()
    unghosted = []

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1" if h == BRAVE else "AppWin")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 123)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: list(z_order))
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.parking, "_pick_ghost_slot", lambda w, hp, h=0: (-3839, 0, 1, True))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1,
        IsIconic=lambda h: 1 if h in iconic else 0,
        IsZoomed=lambda h: 1,
        GetForegroundWindow=lambda: VELOX,
        GetWindowLongW=lambda h, i: 0,
        GetWindowRect=fake_wrect,
        GetWindowPlacement=lambda h, p: 1,
        SetWindowPlacement=lambda h, p: 1,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: (
            z_order.remove(h), z_order.append(h), 1)[-1] if after == 1 else 1,
        ShowWindow=lambda h, c: 1,
    ))

    d = object.__new__(uia.Desk)
    d.ghosts, d._occluded_ghosts, d._occluded_rects, d._occluded_above = {}, set(), {}, {}
    d.parked, d.parker = {}, None
    assert d.ensure_ghost(BRAVE) is True
    assert d._occluded_above[BRAVE] == {VELOX}
    assert z_order == [VELOX, SPOTIFY, BRAVE]                     # Brave is now at HWND_BOTTOM behind Spotify

    # User moves Velox to left half of screen -> Spotify still covers Brave's orig rect in Z-order,
    # but Spotify was originally BEHIND Brave, so reveal_unoccluded MUST unghost Brave!
    rects[VELOX] = (0, 0, 960, 1080)
    d.unghost = lambda h, minimize=True, activate=None: unghosted.append((h, minimize, activate))
    d.reveal_unoccluded(VELOX)
    assert unghosted == [(BRAVE, False, False)]

    # EVENT_SYSTEM_MOVESIZEEND (0x000B) in FocusGuard triggers both on_visibility and on_reveal
    g, _ = _guard(monkeypatch, fg_user=VELOX, idle=0.1)
    rev, vis = [], []
    g.on_reveal = rev.append
    g.on_visibility = vis.append
    g._move_event(None, 0x000B, VELOX, 0, 0, 0, 0)
    assert rev == [VELOX] and vis == [VELOX]


def test_unghost_passive_does_not_slot_behind_when_already_foreground(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    placements, slotted = [], []
    monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda *a: slotted.append(a))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1,
        GetForegroundWindow=lambda: 9,                            # Windows ALREADY gave focus to 9
        SetWindowPlacement=lambda h, p: placements.append((h, p._obj.showCmd)) or 1,
    ))
    d = object.__new__(uia.Desk)
    wp0 = winhands.winapi._WP(uia.ctypes.sizeof(winhands.winapi._WP), 2, 3)               # was maximized
    d.ghosts = {9: wp0}
    d._occluded_ghosts = {9}
    d._occluded_rects = {9: (0, 0, 1920, 1040)}
    d._occluded_above = {9: {77}}
    d.parked = {}
    d.unghost(9, minimize=False, activate=False)
    assert slotted == []                                          # MUST NOT push foreground window behind!
    assert placements == [(9, 3)]                                 # restored cleanly as SW_SHOWMAXIMIZED


def test_min_event_on_first_run_catches_minimize_when_win_hwnd_equals_user(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    g, _ = _guard(monkeypatch, fg_user=9, idle=0.1)
    g.target = 0                                                  # first run: target was 0 when arm() ran
    g.hwnds = set()
    d = object.__new__(uia.Desk)
    d.ghosts, d.detached, d._driven_hwnds, d._dialog_owners = {}, {}, set(), {}
    d._is_internal_min = lambda h: False
    d.win = SimpleNamespace(NativeWindowHandle=9)                 # set mid-run -> d._win_hwnd == 9 == g.user
    g.desk = d
    winhands.winapi._u32.GetForegroundWindow = lambda: 77
    minimized, vis = [], []
    g.on_minimize = minimized.append
    g.on_visibility = vis.append
    g._min_event(None, 0x0016, 9, 0, 0, 0, 0)
    assert minimized == [9] and vis == [9] and 9 in g.hwnds and g.user == 77


def test_on_first_ghost_lazy_once_and_focus_guard_gil_pairing(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    # 1) on_first_ghost fires exactly once on the first real park
    fired = []
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.parking, "_ghost_edge", lambda w, hp, skip_hwnd=0: (1919, 0))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Notepad")
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 1,
        GetWindowPlacement=lambda h, p: 1, SetWindowPlacement=lambda h, p: 1,
        ShowWindow=lambda h, c: 1, SetWindowPos=lambda *a: 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts, d.parker, d.last_ghost_use = {}, None, 0.0
    d.on_first_ghost = lambda: fired.append(1)
    d._first_ghost_fired = False
    assert d.ensure_ghost(10) is True
    assert d.ensure_ghost(20) is True
    assert fired == [1]

    # 2) FocusGuard _gil_held prevents refcount corruption on stray disarm() or double arm()
    gil_calls = []
    monkeypatch.setattr(winhands.winapi, "_fast_gil", gil_calls.append)
    g, _ = _guard(monkeypatch, fg_user=77)
    g._driven = lambda: set()
    winhands.winapi._u32.GetForegroundWindow = lambda: 77
    g.disarm(5.0)                                                 # stray disarm before arm: no _fast_gil(False)!
    assert gil_calls == []
    g.arm()
    g.arm()                                                       # double arm: only one _fast_gil(True)
    g.disarm(5.0)
    g.disarm(5.0)                                                 # double disarm: only one _fast_gil(False)
    assert gil_calls == [True, False]


def test_registry_clears_com_refs_and_check_ghosts_evicts_closed_windows(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    com_a, com_b = object(), object()
    reg = winhands.tree.Registry()
    a = n("button", "Keep", rid=(1,), el=com_a)
    b = n("button", "Drop", rid=(2,), el=com_b, children=[n("text", "Child", rid=(3,), el=com_b)])
    reg.assign(50, [a, b])
    id_a, id_b = reg.id_of(a), reg.id_of(b)
    assert reg.rec[id_b]["el"] is com_b

    # New snapshot drops b -> COM reference "el" and "children" cleared from stale rec
    reg.assign(50, [a])
    assert "el" not in reg.rec[id_b] and reg.rec[id_b]["children"] == ()
    assert reg.rec[id_a]["el"] is com_a

    # check_ghosts evicts closed hwnd 50 from Registry, flat, last, canvas, and stale _dialog_owners
    alive = {60, 70}
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1 if h in alive else 0))
    c = n("button", "Alive", rid=(4,), el=com_a)
    reg.assign(60, [c])
    id_c = reg.id_of(c)
    d = object.__new__(uia.Desk)
    d.ghosts = {50: object(), 60: object()}
    d.reg = reg
    d.flat = {50: [a], 60: [c]}
    d.last = {50: {id_a: "x"}, 60: {id_c: "y"}}
    d.canvas = {50: False, 60: False}
    d._dialog_owners = {50: 99, 80: 70}                           # 80 is _win_hwnd whose owner 70 is still alive!
    d.__dict__["_win_hwnd"] = 80
    d.__dict__["_win"] = SimpleNamespace(NativeWindowHandle=80)
    d.check_ghosts()
    assert 50 not in d.ghosts and 50 not in d.flat and 50 not in d.last and 50 not in d.canvas
    assert 50 not in d.reg.current and id_a not in d.reg.rec and id_b not in d.reg.rec
    assert 50 not in d._dialog_owners and d._dialog_owners[80] == 70
    assert 60 in d.ghosts and 60 in d.flat and id_c in d.reg.rec


def test_exe_cache_respects_ttl_for_reused_pids(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    now = [100.0]
    exe_path = [r"C:\Apps\old.exe"]
    opens = [0]

    def query(h, flags, buf, n_ptr):
        buf.value = exe_path[0]
        return 1

    monkeypatch.setattr(winhands.winapi, "_EXE_CACHE", {})
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(winhands.winapi, "_mk", SimpleNamespace(
        OpenProcess=lambda acc, inh, pid: (opens.__setitem__(0, opens[0] + 1), 123)[1],
        QueryFullProcessImageNameW=query,
        CloseHandle=lambda h: 1,
    ))
    assert winhands.winapi._exe(4444) == "old.exe" and opens[0] == 1
    now[0] += 30.0
    exe_path[0] = r"C:\Apps\new.exe"
    assert winhands.winapi._exe(4444) == "old.exe" and opens[0] == 1          # still cached within 60s TTL
    now[0] += 31.0
    assert winhands.winapi._exe(4444) == "new.exe" and opens[0] == 2          # TTL expired: re-queried reused PID


def test_windows_and_wait_window_use_pure_win32_without_com_for_non_matches(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    titles = {10: "Other App", 20: "Target Studio", 30: "Toast"}
    exes = {10: "other.exe", 20: "brave.exe", 30: "ShellExperienceHost.exe"}
    com_calls = []

    def fake_rect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (0, 0, 1000, 800)
        return 1

    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [10, 30, 20])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: titles[h])
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: h)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: exes[pid])
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 20, GetWindowRect=fake_rect,
        IsIconic=lambda h: 0, IsZoomed=lambda h: 1, IsWindow=lambda h: 1,
    ))

    # Desk.windows() makes ZERO COM calls (auto is None!)
    d = object.__new__(uia.Desk)
    d.ghosts, d.hidden, d.deny = {}, set(), []
    d.stop = lambda: None
    d.auto = None
    out = d.windows()
    assert 'hwnd=20 "Target Studio" exe=brave.exe [0,0,1000,800] max foreground' in out

    # Desk.wait_window() checks before sleeping and calls ControlFromHandle ONLY for matching hwnd 20
    sleeps = []
    monkeypatch.setattr(uia.time, "sleep", sleeps.append)
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: (com_calls.append(h), _Win(h, titles[h]))[1])
    assert d.wait_window(title="Target", exe="brave.exe", timeout=1.0) == "Target Studio"
    assert com_calls == [20] and sleeps == []


def test_window_locks_remove_claim_skips_unlink_when_peer_holds_mutex(tmp_path, monkeypatch):
    import json, os, time
    from types import SimpleNamespace
    from winhands import uia

    claim_f = tmp_path / "hwnd-99.json"
    claim_f.write_text(json.dumps({"pid": os.getpid(), "hwnd": 99, "state": "idle", "ts": time.time()}),
                       encoding="utf-8")
    # Simulate another process currently holding the mutex (WAIT_TIMEOUT = 0x102)
    monkeypatch.setattr(winhands.winapi, "_mk", SimpleNamespace(
        CreateMutexW=lambda *a: 555,
        WaitForSingleObject=lambda h, ms: 0x00000102,
        ReleaseMutex=lambda h: 1,
        CloseHandle=lambda h: 1,
    ))
    wl = winhands.locking.WindowLocks(lock_dir=tmp_path)
    wl._remove_claim(99, locked=False)
    assert claim_f.exists()                                       # did NOT unlink while peer held mutex

    # When mutex IS acquired (WAIT_OBJECT_0 = 0), own claim IS removed atomically
    monkeypatch.setattr(winhands.winapi._mk, "WaitForSingleObject", lambda h, ms: 0)
    wl._remove_claim(99, locked=False)
    assert not claim_f.exists()


def test_occlusion_keeper_sentinel_lifecycle_and_shell_invisibility(monkeypatch, tmp_path):
    import ctypes, ctypes.wintypes as W
    from winhands import uia

    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
    u.FindWindowW.restype = W.HWND

    ok = winhands.parking.OcclusionKeeper()
    assert ok.active is False and ok._sentinel == 0  # dormant until first acquire()
    try:
        assert ok.acquire(pulse=True, follow_ms=0) is True
        assert ok.active is True and ok._sentinel != 0
        assert winhands.winapi._class_name(ok._sentinel) == "TaskListThumbnailWnd"
        # Child of HWND_MESSAGE: invisible to FindWindowW and top-level EnumWindows!
        assert ok._sentinel not in winhands.winapi._top_hwnds()
        found = u.FindWindowW("TaskListThumbnailWnd", None)
        assert found != ok._sentinel
        assert ok.poke() is True
        ok.release()
        assert ok.active is False
    finally:
        ok.stop()
    assert ok._sentinel == 0 and ok._host == 0


def test_dialog_parker_parks_awake_bg_owner_dialogs_offscreen_and_skips_when_foreground(monkeypatch):
    import threading
    from types import SimpleNamespace
    from winhands import uia

    moved = []
    fg = [77]

    def fake_wrect(h, r):
        if h == 500:  # #32770 dialog popped on screen
            r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (300, 200, 900, 700)
        else:         # Brave sitting in-place behind Velox at (-9, -9, 1929, 1029)
            r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (-9, -9, 1929, 1029)
        return 1

    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "#32770" if h == 500 else "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: 9 if (h == 500 and f == 3) else 1,
        GetDesktopWindow=lambda: 1,
        GetForegroundWindow=lambda: fg[0],
        IsWindowEnabled=lambda h: 0,
        GetWindowRect=fake_wrect,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: moved.append((h, x, y)) or 1,
        IsWindow=lambda h: 1,
    ))

    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg, d.parked, d._park_lock = {}, {9}, {}, threading.Lock()

    # Brave is behind Velox (fg=77): dialog MUST move completely off-screen (-15940, 60), NOT onto screen!
    d._park(500)
    assert moved == [(500, -15940, 60)]
    assert 500 in d.parked

    # Restore dialog when user summons Brave
    d._unpark(9)
    assert moved[-1] == (500, 300, 200) and not d.parked

    # If Brave IS foreground (user is watching it), _park leaves the dialog on screen
    moved.clear()
    fg[0] = 9
    d._park(500)
    assert moved == []


def test_pulse_wake_and_ensure_ready_use_occlusion_keeper_without_window_movement(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    swp, occ_ev = [], []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 0, GetForegroundWindow=lambda: 77,
        SetWindowPos=lambda *a: swp.append(a) or 1, ShowWindow=lambda *a: swp.append(("show", a)) or 1,
    ))

    class FakeOcc:
        active = True

        def acquire(self, pulse=True, follow_ms=80):
            self.active = True
            occ_ev.append(("acquire", pulse))
            return True

        def poke(self, follow_ms=0):
            occ_ev.append(("poke", follow_ms))
            return True

    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg, d._occ_dirty = {}, {9}, {9}
    d.occlusion = FakeOcc()
    d.lock_window = lambda h: None
    d.ensure_ghost = lambda h: True

    d.ensure_ready(9)
    assert swp == []  # zero window movement or minimize/restore!
    assert ("poke", 0) in occ_ev and 9 not in d._occ_dirty

    occ_ev.clear()
    d._pulse_wake(9, hold=0.30)
    assert swp == []
    assert ("acquire", True) in occ_ev


def test_focus_guard_allows_clicking_exposed_window_and_notifies_background_switch(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    summoned, bg_notified, gave_back = [], [], []
    rects = {10: (0, 0, 960, 1020), 20: (960, 0, 1920, 1020)}  # Velox left half, Brave right half (exposed!)
    cursor = [1200, 400]
    under_win = [20]

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    def fake_cpos(pt):
        pt._obj.x, pt._obj.y = cursor[0], cursor[1]
        return 1

    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: 0.05)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1" if h == 20 else "Tauri Window")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: h * 10)
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: True)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 0,
        GetAncestor=lambda h, f: h,
        GetWindowRect=fake_wrect,
        GetCursorPos=fake_cpos,
        WindowFromPoint=lambda pt: under_win[0],
        GetAsyncKeyState=lambda vk: 0x8001 if vk == 0x01 else 0,
    ))

    d = SimpleNamespace(ghosts={}, detached={}, _win_hwnd=20, _driven_hwnds={20}, before={10, 20})
    fg = winhands.focus.FocusGuard(lambda: d)
    fg.user = 10
    fg.hwnds = {20}
    fg.until = float("inf")
    fg.on_summon = summoned.append
    fg.on_background = bg_notified.append
    fg._give_back = gave_back.append

    # 1. User moved Velox to left half and clicked directly on exposed Brave at (1200, 400): do NOT fight!
    fg.check(20)
    assert summoned == [20] and gave_back == [] and fg.user == 20

    # 2. User switches back to Velox (10): FocusGuard proactively notifies on_background(20)
    fg.check(10)
    assert fg.user == 10 and bg_notified == [20]

    # 3. If cursor is INSIDE Velox (500, 400) and Brave (20) steals focus, FocusGuard STILL blocks it!
    fg.hwnds.add(20)
    cursor[:] = [500, 400]
    fg.check(20)
    assert gave_back == [20]

    # 4. Clicking taskbar (non-user shell window) must NOT fire on_background
    bg_notified.clear()
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: False)
    fg.check(99)
    assert bg_notified == []


def test_occlusion_keeper_concurrent_acquire_and_stale_poke_safety(monkeypatch, tmp_path):
    import threading
    from winhands import uia

    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    # 1. Concurrent acquire() calls spawn exactly ONE winhands-occ thread, and stop() leaves ZERO leaked threads.
    ok = winhands.parking.OcclusionKeeper()
    before_occ = [t for t in threading.enumerate() if t.name == "winhands-occ"]
    barrier = threading.Barrier(4)
    results = []

    def worker():
        barrier.wait()
        results.append(ok.acquire(pulse=True, follow_ms=0))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(3)
    try:
        assert results == [True, True, True, True]
        during_occ = [t for t in threading.enumerate() if t.name == "winhands-occ"]
        assert len(during_occ) - len(before_occ) == 1
    finally:
        ok.stop()
    after_occ = [t for t in threading.enumerate() if t.name == "winhands-occ"]
    assert len(after_occ) == len(before_occ)

    # 2. A stale _OCC_WM_POKE delivered after release() (_active=False) MUST NOT emit EVENT_OBJECT_SHOW or SetTimer.
    emitted = []
    ok2 = winhands.parking.OcclusionKeeper()
    ok2._sentinel = 12345
    ok2._active = False
    with monkeypatch.context() as mp:
        mp.setattr(winhands.winapi._mu, "NotifyWinEvent", lambda *a: emitted.append(("ev", a)))
        mp.setattr(winhands.winapi._mu, "SetTimer", lambda *a: emitted.append(("timer", a)) or 1)
        assert ok2._wndproc(999, winhands.parking._OCC_WM_POKE, 80, 0) == 0
    assert emitted == []

    # 3. Direct stop() while active MUST still emit EVENT_OBJECT_HIDE (0x8003) before destroying sentinel.
    stop_events = []
    orig_nwe = winhands.winapi._mu.NotifyWinEvent
    monkeypatch.setattr(winhands.winapi._mu, "NotifyWinEvent", lambda ev, h, o, c: (stop_events.append((ev, h)), orig_nwe(ev, h, o, c))[1])
    ok3 = winhands.parking.OcclusionKeeper()
    try:
        assert ok3.acquire(pulse=True, follow_ms=0) is True
        sent_h = ok3._sentinel
        uia.time.sleep(0.05)
    finally:
        ok3.stop()
    assert (0x8002, sent_h) in stop_events and (0x8003, sent_h) in stop_events



def test_check_ghosts_releases_occlusion_and_parker_when_last_awake_bg_closes(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    ev = []
    alive = {9}
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1 if h in alive else 0))

    class FakeOcc:
        active = True

        def release(self):
            self.active = False
            ev.append("occ.release")

    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg = {}, {9}
    d.parker = SimpleNamespace(stop=lambda: ev.append("parker.stop"))
    d.occlusion = FakeOcc()

    d.check_ghosts()
    assert 9 in d._awake_bg and ev == []

    alive.clear()  # user closed the last background-driven Brave window
    d.check_ghosts()
    assert not d._awake_bg and ev == ["parker.stop", "occ.release"]


def test_needs_wake_detects_blank_nested_oopif_document_and_ignores_tiny_iframes():
    from winhands import uia

    def node(role, name="", rect=(0, 0, 1920, 1020), children=(), canvas=False):
        return {"role": role, "name": name, "rect": rect, "children": list(children), "canvas": canvas}

    # Power Apps Studio: outer shell doc is populated, nested authoring OOPIF doc collapsed to a single canvas pane
    studio_blank_oopif = node("window", "Power Apps Studio - Brave", children=[
        node("document", "Power Apps Studio", children=[
            node("button", "Iniciador", rect=(0, 0, 48, 48)),
            node("button", "Ayuda", rect=(1800, 0, 1848, 48)),
            node("document", "Ficha 0 QA - Guardada", rect=(0, 80, 1920, 1020), children=[
                node("pane", "", rect=(0, 80, 1920, 1020), canvas=True),
            ]),
        ]),
    ])
    assert winhands.tree._needs_wake(studio_blank_oopif) is True

    # Tiny 0x0 / 1x1 hidden tracking iframe inside a populated page must NOT trigger wake
    with_tiny_iframe = node("window", "App - Brave", children=[
        node("document", "App", children=[
            node("button", "Save", rect=(10, 10, 80, 40)),
            node("document", "", rect=(0, 0, 1, 1), children=[]),
        ]),
    ])
    assert winhands.tree._needs_wake(with_tiny_iframe) is False

    # Populated nested OOPIF returns False
    studio_loaded = node("window", "Power Apps Studio - Brave", children=[
        node("document", "Power Apps Studio", children=[
            node("button", "Iniciador", rect=(0, 0, 48, 48)),
            node("document", "Ficha 0 QA - Guardada", rect=(0, 80, 1920, 1020), children=[
                node("tree", "Vista de árbol", rect=(0, 120, 300, 900), children=[
                    node("tree item", "ScreenMenu", rect=(10, 140, 280, 170)),
                ]),
            ]),
        ]),
    ])
    assert winhands.tree._needs_wake(studio_loaded) is False


def test_tree_uses_cr_ghost_for_awake_bg_and_occlusion_keeper_cycle_emits_hide_then_show(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia

    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    used_cr = []

    class FakeEl:
        def BuildUpdatedCache(self, cr):
            used_cr.append(cr)
            return SimpleNamespace(GetCachedChildren=lambda: None)

    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg = {}, {99}
    d.cr, d.cr_ghost = "CR_NORMAL", "CR_GHOST"
    d._node = lambda e: {"rid": (1,), "role": "window", "name": "Brave", "value": "", "rect": (0, 0, 1000, 800),
                         "focused": False, "enabled": True, "selected": None, "checked": None, "expanded": None,
                         "settable": False, "scrollable": False, "invoke": False, "sel_ok": False,
                         "toggle_ok": False, "expand_ok": False, "legacy": False, "el": e, "children": []}
    w = SimpleNamespace(NativeWindowHandle=99, Element=FakeEl())
    d._tree(w, ghost=False)
    assert used_cr == ["CR_GHOST"]

    # OcclusionKeeper.cycle() emits EVENT_OBJECT_HIDE (0x8003) followed by EVENT_OBJECT_SHOW (0x8002)
    events = []
    orig_nwe = winhands.winapi._mu.NotifyWinEvent
    monkeypatch.setattr(winhands.winapi._mu, "NotifyWinEvent", lambda ev, h, o, c: (events.append((ev, h)), orig_nwe(ev, h, o, c))[1])
    ok = winhands.parking.OcclusionKeeper()
    try:
        assert ok.acquire(pulse=True, follow_ms=0) is True
        uia.time.sleep(0.05)
        events.clear()
        assert ok.cycle(gap_ms=30, follow_ms=0) is True
        uia.time.sleep(0.12)
        sent = ok._sentinel
        assert events[:2] == [(0x8003, sent), (0x8002, sent)]
    finally:
        ok.stop()


def test_after_action_ignores_unrelated_user_windows_in_background_mode(monkeypatch):
    from winhands import uia

    brave = _Win(10, "Power Apps Studio - Brave")
    chrome_dl = _Win(20, "Historial de descargas recientes")
    brave_dlg = _Win(30, "¿Quieres salir del sitio web?", "#32770")
    pids = {10: 1000, 20: 2000, 30: 1000}
    anc = {10: 10, 20: 20, 30: 10}

    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: pids.get(h, 0))
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: h == 30)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    class U(_U32):
        def GetAncestor(self, h, f):
            return anc.get(h, h)

    monkeypatch.setattr(winhands.winapi, "_u32", U(fg=20))

    d = object.__new__(uia.Desk)
    d.win, d.before, d.canvas, d.ghosts, d.hidden, d.acted = brave, {10}, {}, {}, set(), True
    d._alive = lambda w: True
    d.check_ghosts = lambda: None
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {10: brave, 20: chrome_dl, 30: brave_dlg}[h]})()
    d.observe = lambda target=None, mode="tree": {"text": f"obs:{d.win.Name}:{mode}"}

    # Case 1: User opens Chrome download bubble (PID 2000 != Brave PID 1000) -> MUST NOT hijack d.win!
    titles = {10: brave.Name, 20: chrome_dl.Name, 30: brave_dlg.Name}
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: titles.get(h, ""))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [20, 10])
    out = d.after_action()
    assert d.win is brave and out == "obs:Power Apps Studio - Brave:diff"
    assert 20 in d.before  # recorded so it won't re-trigger

    # Case 2: Brave itself opens a modal dialog (same PID / owned by Brave) -> STILL targeted normally!
    d.acted = True
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [30, 20, 10])
    out2 = d.after_action()
    assert d.win is brave_dlg and out2 == "obs:¿Quieres salir del sitio web?:tree"


def test_after_action_honors_run_consent_captured_in_mark_after_consent_reset(monkeypatch):
    from winhands import uia

    brave = _Win(10, "Power Apps Studio - Brave")
    other_app = _Win(20, "Notepad")
    pids = {10: 1000, 20: 2000}

    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: pids.get(h, 0))
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: False)
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: {10: brave.Name, 20: other_app.Name}.get(h, ""))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    class U(_U32):
        def GetAncestor(self, h, f):
            return h

    monkeypatch.setattr(winhands.winapi, "_u32", U(fg=20))

    d = object.__new__(uia.Desk)
    d.win, d.canvas, d.ghosts, d.hidden = brave, {}, {}, set()
    d._alive = lambda w: True
    d.check_ghosts = lambda: None
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {10: brave, 20: other_app}[h]})()
    d.observe = lambda target=None, mode="tree": {"text": f"obs:{d.win.Name}:{mode}"}

    # Simulate server._exec(..., confirm=True): consent=True during mark(), reset to False before after_action().
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [10])
    monkeypatch.setattr(uia.inputs, "consent", True)
    d.mark()
    assert d._run_consent is True
    d.acted = True
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [20, 10])
    out = d.after_action()
    assert d.win is other_app and out == "obs:Notepad:tree"
    assert d._run_consent is False  # cleared in finally so next background run filters unrelated PIDs again


def test_occlusion_keeper_stop_and_wndproc_ignore_stale_generation_handles(monkeypatch):
    import threading
    from winhands import uia

    events = []
    quits = []
    monkeypatch.setattr(winhands.winapi._mu, "NotifyWinEvent", lambda ev, h, oid, cid: events.append((ev, h)))
    monkeypatch.setattr(winhands.winapi._mu, "SetTimer", lambda h, tid, ms, cb: 1)
    monkeypatch.setattr(winhands.winapi._mu, "KillTimer", lambda h, tid: 1)
    monkeypatch.setattr(winhands.winapi._mu, "PostQuitMessage", lambda rc: quits.append(rc))

    # 1. Stale generation H1=100 draining _wndproc while generation H2=200/S2=201 is live
    ok = winhands.parking.OcclusionKeeper()
    ok._host, ok._sentinel, ok._active, ok._cycle_follow = 200, 201, True, 100
    ok._wndproc(100, winhands.parking._OCC_WM_HIDE, 0, 0)
    assert ok._cycle_follow == 100 and events == []  # must NEVER clobber gen+1 or emit HIDE on S2=201
    ok._wndproc(100, winhands.parking._OCC_WM_STOP, 1, 101)
    assert ok._cycle_follow == 100 and events == [] and quits == [0]  # active gen+1 blocks stale HIDE(101)

    # _OCC_WM_POKE mid-cycle on current host clears _cycle_follow so timer 2 never fires stale follow-up
    ok._wndproc(200, winhands.parking._OCC_WM_POKE, 0, 0)
    assert ok._cycle_follow == 0 and events == [(0x8002, 201)]

    # 2. stop() racing a newly spawned thread detaches & joins the actual stopped thread (never leaves dead host live)
    posted = []
    monkeypatch.setattr(winhands.winapi._mu, "PostMessageW", lambda h, m, w, l: posted.append((h, m, w, l)) or 1)
    monkeypatch.setattr(winhands.parking.OcclusionKeeper, "_other_occ_active", staticmethod(lambda: False))
    ok2 = winhands.parking.OcclusionKeeper()
    joined = []

    class FakeThread:
        def __init__(self, name):
            self.name = name
            self._alive = True

        def is_alive(self):
            return self._alive

        def join(self, timeout=None):
            joined.append(self.name)
            self._alive = False

    t1, t2 = FakeThread("t1"), FakeThread("t2")
    r2 = threading.Event()
    r2.set()

    class SwapReady:
        def wait(self, timeout=None):
            with ok2._lock:
                ok2._thread = t2
                ok2._host, ok2._sentinel, ok2._tid = 300, 301, 302
                ok2._ready = r2
            return True

    ok2._thread = t1
    ok2._ready = SwapReady()
    ok2._host, ok2._sentinel, ok2._tid, ok2._active = 100, 101, 102, True
    ok2.stop()
    assert ok2._thread is None and ok2._host == 0 and ok2._sentinel == 0 and ok2._tid == 0
    assert posted == [(300, winhands.parking._OCC_WM_STOP, 1, 301)]
    assert joined == ["t2"]


def test_snap_escalates_awake_bg_oopif_to_non_occ_pulse_and_framechanged_without_minimize(monkeypatch):
    from winhands import uia

    swp_calls = []
    cycles = []
    pulses = []

    class FakeOcc:
        active = True

        def cycle(self, gap_ms=45, follow_ms=100):
            cycles.append((gap_ms, follow_ms))
            return True

    class U(_U32):
        def SetWindowPos(self, h, after, x, y, w, ht, f):
            swp_calls.append((h, x, y, w, ht, f))
            return 1

        def GetWindowRect(self, h, r):
            r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = 0, 0, 1920, 1080
            return 1

        def IsIconic(self, h):
            return 0

        def IsZoomed(self, h):
            return 1

    monkeypatch.setattr(winhands.winapi, "_u32", U())
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(winhands.parking, "_pick_ghost_slot", lambda w, hp, h=0: (0, 0, 1, False))  # fully covered single monitor
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg, d.occlusion = {}, {10}, FakeOcc()
    d._occluded_ghosts = {}
    d._woke_at = {}

    # 1. Direct _pulse_wake(allow_occ=False) on fully covered single monitor uses SWP_FRAMECHANGED + occ.cycle()
    d._pulse_wake(10, hold=0.05, allow_occ=False)
    assert any(c[5] == 0x0037 for c in swp_calls)
    assert len(cycles) == 1

    # 2. _snap escalates once to _pulse_wake(h, hold=0.24, allow_occ=False) when _awake_bg OOPIF stays blank
    blank_tree = n("window", "Studio - Brave", rect=(0, 0, 1920, 1080), children=[
        n("document", "Power Apps", rect=(0, 80, 1920, 1080), children=[
            n("document", "Ficha 0 QA", rect=(0, 120, 1920, 1080), children=[
                n("pane", "", rect=(0, 120, 1920, 1080), canvas=True)
            ])
        ])
    ])
    good_tree = n("window", "Studio - Brave", rect=(0, 0, 1920, 1080), children=[
        n("document", "Power Apps", rect=(0, 80, 1920, 1080), children=[
            n("document", "Ficha 0 QA", rect=(0, 120, 1920, 1080), children=[
                n("tree item", "ScreenMenu", rect=(20, 200, 220, 224))
            ])
        ])
    ])
    calls = [0]

    def fake_tree(w, ghost=False):
        calls[0] += 1
        return good_tree if pulses else blank_tree

    d.ensure_ghost = lambda h: True
    d._tree = fake_tree
    d._popups = lambda w: []
    d._wake_page = lambda h, m: True  # first wake ran, but OOPIF stayed blank
    d._pulse_wake = lambda h, hold=0.18, allow_occ=True: pulses.append((h, hold, allow_occ))
    d._win_hwnd = 10
    d.canvas = {}
    d.flat = {}
    d.reg = winhands.tree.Registry()
    win = _Win(10, "Studio - Brave")
    d._snap(win)
    assert pulses == [(10, 0.24, False)]
    assert any(n["role"] == "tree item" for n in d.flat[10])


def test_copy_reads_text_and_document_via_text_pattern_and_never_returns_omnibox_url(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    xml_full = "<?xml version='1.0'?><feed>" + ("<entry>row</entry>" * 40) + "</feed>"
    clip_calls = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: clip_calls.append("save") or [])
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda p: clip_calls.append("restore"))
    monkeypatch.setattr(winhands.clipboard, "_clip_set_transient", lambda t: clip_calls.append(("set", t)))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    class FakeTP:
        DocumentRange = SimpleNamespace(GetText=lambda n: xml_full)

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._reset_wake = lambda h=None: None
    d._id = lambda i, name, role: i

    # 1. role="text" with TextPattern reads full untruncated XML with zero clipboard touch
    rec_txt = {"hwnd": 9, "role": "text", "name": xml_full[:200], "rect": (0, 100, 800, 4000)}
    d._checked = lambda i: (rec_txt, rec_txt)
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=False, Name=xml_full, GetTextPattern=lambda: FakeTP())
    assert d.copy(1826) == xml_full
    assert clip_calls == []

    # 2. role="text" without TextPattern falls back to untruncated ctl.Name (zero clipboard touch)
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=False, Name=xml_full)
    assert d.copy(1826) == xml_full
    assert clip_calls == []

    # 3. role="document" with TextPattern reads full page even when Omnibox kept keyboard focus
    rec_doc = {"hwnd": 9, "role": "document", "name": "SharePoint XML",
               "value": "https://tenant.sharepoint.com/_api/web/lists", "rect": (0, 80, 1920, 1080)}
    d._checked = lambda i: (rec_doc, rec_doc)
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=False, GetTextPattern=lambda: FakeTP())
    assert d.copy(1820) == xml_full
    assert clip_calls == []

    # 4. role="document" without TextPattern: if Ctrl+A/C returns the Omnibox URL, retries gutter click & never returns URL
    clicks = []
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: clicks.append((x, y, hwnd)))
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, hwnd=None: None)
    import itertools
    ticks = itertools.count(0.0, 0.2)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: "https://tenant.sharepoint.com/_api/web/lists" if len(clicks) < 2 else xml_full)
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=False)
    assert d.copy(1820) == xml_full
    assert len(clicks) == 2


def test_paste_retries_with_rearmed_active_and_refocus_when_first_ctrl_v_times_out(monkeypatch):
    import itertools
    from winhands import uia

    log = []
    attempt = [0]

    class ReadFactory:
        def __call__(self, text):
            attempt[0] += 1
            cur = attempt[0]
            log.append(("offer", cur, len(text)))

            class Ev:
                def wait(self, timeout):
                    if cur == 1:
                        return False  # first Ctrl+V went unread (cold Monaco / lost WA_ACTIVE)
                    log.append("read_on_retry")
                    return True

            return Ev()

    ticks = itertools.count(0.0, 0.7)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: log.append(("key", spec)))
    monkeypatch.setattr(uia.inputs, "fake_active", {9})
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda s: log.append(("restore", s)))
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", ReadFactory())

    rec = {"hwnd": 9, "role": "edit", "name": "Campo de edición de fórmula de Power Fx.",
           "rect": (100, 100, 900, 140), "settable": True}
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = lambda h: None
    d._reset_wake = lambda h=None: None
    d._id = lambda i, name, role: i
    d._checked = lambda i: (rec, rec)
    d._focus_edit = lambda r, lv, h, click=False: log.append(("focus", h in uia.inputs.fake_active)) or True
    d._holds_all = lambda h, text: True  # reads through the clipboard

    payload = "If(varX;\n" + ("    Set(a; 1);\n" * 100) + ")"
    d.set_value(603, payload)
    assert ("offer", 1, len(payload)) in log
    assert ("offer", 2, len(payload)) in log
    assert ("focus", False) in log  # WA_ACTIVE was discarded before retry focus!
    assert "read_on_retry" in log
    assert log[-1] == ("restore", "prev")


def test_covered_background_browser_skips_detach_tab_on_ctrl_t_and_tab_click(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    d, w, clicks = _browser_desk(monkeypatch)
    h = w.NativeWindowHandle
    d.auto = SimpleNamespace()
    d.detached = {}
    d.ghosts = {}
    d._awake_bg = {h}
    d.stop = lambda: None
    d.confirmed = False
    d._reset_wake = lambda h=None: None
    d._is_strip_tab = staticmethod(lambda hh, y0: y0 < 90)
    detached_calls = []
    d.detach_tab = lambda rec, live: (detached_calls.append(rec["name"]), True)[1]
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 777)
    monkeypatch.setattr(winhands.winapi._u32, "IsIconic", lambda hh: 0)
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda hh, ghost=False: False)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda hh, x, y: hh)
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    trees = [
        {"role": "window", "name": "Chrome", "rect": (0, 0, 800, 600), "children": [
            {"role": "tab item", "name": "Ventilador", "rect": (50, 10, 150, 30), "selected": True, "children": []},
            {"role": "button", "name": "Nueva pestaña", "rect": (400, 10, 440, 30), "children": []},
        ]},
        {"role": "window", "name": "Chrome", "rect": (0, 0, 800, 600), "children": [
            {"role": "tab item", "name": "Ventilador", "rect": (50, 10, 150, 30), "selected": False, "children": []},
            {"role": "tab item", "name": "Nueva pestaña", "rect": (160, 10, 300, 30), "selected": True, "children": []},
            {"role": "button", "name": "Nueva pestaña", "rect": (400, 10, 440, 30), "children": []},
        ]},
    ]
    idx = [0]
    d._tree = lambda win, ghost=False: trees[min(idx[0], len(trees) - 1)]
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, *a, **kw: (clicks.append((x, y)), idx.__setitem__(0, 1)))

    # 1. Occluded background browser (even when _awake_bg): ctrl+t stays inside Chrome (zero detach, zero flash)
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda hh, ghost=False: True)
    assert d._browser_key(w, "ctrl+t") is True
    assert detached_calls == [] and len(clicks) == 1

    # 2. Occluded background browser: clicking an unselected strip tab vclicks inside Chrome without detaching
    strip = {"hwnd": h, "role": "tab item", "name": "Crema", "rect": (160, 10, 300, 30),
             "selected": False, "invoke": True, "legacy": False, "toggle_ok": False, "sel_ok": False}
    d._id = lambda i, name, role: 89
    d._checked = lambda i: (strip, {"role": "tab item", "name": "Crema", "enabled": True, "rect": strip["rect"]})
    d.click(89)
    assert detached_calls == [] and len(clicks) == 2

    # 3. Ghosted browser: also skips detach on ctrl+t and tab click
    d.ghosts = {h: object()}
    idx[0] = 0
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda hh, ghost=False: False)
    assert d._browser_key(w, "ctrl+t") is True
    d.click(89)
    assert detached_calls == []

    # 4. Exposed side-monitor browser (not ghost, not iconic, not occluded) STILL detaches even if in _awake_bg!
    d.ghosts = {}
    d._awake_bg = {h}
    idx[0] = 0
    assert d._browser_key(w, "ctrl+t") is True
    d.click(89)
    assert detached_calls == ["Nueva pestaña", "Crema"]


def test_pulse_wake_fallback_preserves_rcnorm_and_handles_missing_rect(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    events = []
    have_rect = [True]

    def fake_wrect(h, r):
        if not have_rect[0]:
            return 0
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = 0, -1080, 1920, 0
        return 1

    def fake_get_wp(h, p):
        p._obj.flags, p._obj.showCmd = 2, 3
        p._obj.rcNorm.left, p._obj.rcNorm.top, p._obj.rcNorm.right, p._obj.rcNorm.bottom = 100, -900, 1200, -100
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 77,
        GetWindowRect=fake_wrect,
        GetWindowPlacement=fake_get_wp,
        SetWindowPlacement=lambda h, p: events.append((
            "wp", p._obj.showCmd,
            (p._obj.rcNorm.left, p._obj.rcNorm.top, p._obj.rcNorm.right, p._obj.rcNorm.bottom),
        )) or 1,
        ShowWindow=lambda h, cmd: events.append(("show", cmd)) or 1,
        IsZoomed=lambda h: 1,
        IsIconic=lambda h: 0,
        GetWindowLongW=lambda h, idx: 0,
        SetWindowLongW=lambda h, idx, v: 0,
    ))
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [77, 10])
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.parking, "_pick_ghost_slot", lambda w, hp, h=0: (0, 0, 1, False))
    monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda h, after, x, y, w, hp, fl: events.append(("slot", h, after, x, y, w, hp, fl)))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))

    d = object.__new__(uia.Desk)
    d.ghosts = {}
    d._mark_internal_min = lambda h: None
    d._pulse_wake(10, hold=0.05, allow_occ=False)

    wp_idx = next(i for i, e in enumerate(events) if e[0] == "wp")
    show4_idx = next(i for i, e in enumerate(events) if e == ("show", 4))
    slots = [(i, e) for i, e in enumerate(events) if e[0] == "slot"]
    assert events[wp_idx][2] == (100, -900, 1200, -100)  # original rcNormalPosition preserved verbatim!
    assert wp_idx < slots[0][0] < show4_idx < slots[-1][0]
    assert slots[-1][1][:7] == ("slot", 10, 77, 0, -1080, 1920, 1080)

    # When GetWindowRect fails (w==0, hp==0), must pass SWP_NOSIZE|SWP_NOMOVE (0x0013|0x0020), never shrink to 0x0!
    events.clear()
    have_rect[0] = False
    d._pulse_wake(10, hold=0.05, allow_occ=False)
    slots2 = [e for e in events if e[0] == "slot"]
    assert slots2[-1] == ("slot", 10, 77, 0, 0, 0, 0, 0x0013 | 0x0020)


def test_occlusion_keeper_release_then_stop_still_emits_hide(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia

    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    notified, posted = [], []
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(
        PostMessageW=lambda h, m, wp, lp: posted.append((h, m, wp, lp)) or 1,
        PostThreadMessageW=lambda *a: 1,
        KillTimer=lambda *a: 1,
        NotifyWinEvent=lambda ev, h, obj, ch: notified.append((ev, h)),
        PostQuitMessage=lambda code: None,
        DefWindowProcW=lambda *a: 0,
    ))

    occ = winhands.parking.OcclusionKeeper()
    occ._active = True
    occ._host = 200
    occ._sentinel = 201
    occ._cycle_follow = 80

    # Exact server._teardown() order: release() immediately followed by stop() before _wndproc drains messages
    occ.release()
    occ.stop()
    assert occ._cycle_follow == 0
    assert posted[0] == (200, winhands.parking._OCC_WM_HIDE, 0, 201)
    assert posted[1] == (200, winhands.parking._OCC_WM_STOP, 0, 201)

    # Now drain the queued messages after stop() zeroed _host/_sentinel: HIDE MUST STILL FIRE!
    for h, m, wp, lp in posted:
        occ._wndproc(h, m, wp, lp)
    assert notified == [(0x8003, 201)]

    # Stale _OCC_WM_HIDE arriving after a new acquire() made _active=True must NOT emit HIDE!
    notified.clear()
    occ._active = True
    occ._host = 300
    occ._sentinel = 301
    occ._wndproc(200, winhands.parking._OCC_WM_HIDE, 0, 201)
    assert notified == []


def test_occlusion_keeper_stop_bumps_gen_so_inflight_loop_never_publishes(monkeypatch, tmp_path):
    import threading
    from types import SimpleNamespace
    from winhands import uia

    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    entered_loop = threading.Event()
    allow_publish = threading.Event()
    destroyed, unhooked, getmsg_called = [], [], []

    def fake_set_hook(*a):
        entered_loop.set()
        allow_publish.wait(2.0)
        return 555

    monkeypatch.setattr(winhands.parking, "_OCC_CLS_REGISTERED", True)
    monkeypatch.setattr(winhands.winapi, "_mk", SimpleNamespace(GetModuleHandleW=lambda n: 1, GetCurrentThreadId=lambda: 999))
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(
        PeekMessageW=lambda *a: 0,
        RegisterClassW=lambda *a: 1,
        UnregisterClassW=lambda *a: 1,
        CreateWindowExW=lambda ex, cls, *a: 201 if cls == "TaskListThumbnailWnd" else 200,
        SetWinEventHook=fake_set_hook,
        UnhookWinEvent=lambda h: unhooked.append(h) or 1,
        DestroyWindow=lambda h: destroyed.append(h) or 1,
        GetMessageW=lambda *a: getmsg_called.append(1) or 0,
        PostMessageW=lambda *a: 1,
        PostThreadMessageW=lambda *a: 1,
    ))

    occ = winhands.parking.OcclusionKeeper()
    occ._gen = 1
    ready = threading.Event()
    t = threading.Thread(target=occ._loop, args=(1, ready), daemon=True)
    occ._thread = t
    occ._ready = ready
    t.start()
    assert entered_loop.wait(2.0)

    # stop() clears thread while _loop is still in setup (timeout before ready)
    monkeypatch.setattr(ready, "wait", lambda timeout=None: False)
    occ.stop()
    assert occ._gen > 1
    assert occ._host == 0 and occ._sentinel == 0

    # When _loop resumes, it sees stale gen, cleans up hook/windows, and never enters GetMessageW
    allow_publish.set()
    t.join(2.0)
    assert not t.is_alive()
    assert occ._host == 0 and occ._sentinel == 0
    assert 555 in unhooked
    assert 201 in destroyed and 200 in destroyed
    assert getmsg_called == []


def test_paste_offer_foreign_reader_extends_restore_floor_without_double_paste(monkeypatch):
    import threading
    from types import SimpleNamespace
    from winhands import uia

    # 1. _PasteOffer detects foreign reader PID via GetOpenClipboardWindow() during WM_RENDERFORMAT
    put_calls = []
    monkeypatch.setattr(winhands.clipboard, "_clip_put_bytes", lambda fmt, raw: put_calls.append((fmt, raw)) or True)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 999 if h == 88 else 42)
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(
        GetOpenClipboardWindow=lambda: 88,
        DefWindowProcW=lambda *a: 0,
    ))
    po = object.__new__(winhands.clipboard._PasteOffer)
    po.hwnd, po.data, po.target_pid = 10, b"x\x00\x00\x00", 42
    po.read = threading.Event()
    po.foreign_read = False
    po._wndproc(10, 0x0305, 13, 0)
    assert len(put_calls) == 1 and po.read.is_set() and po.foreign_read is True

    # 2. Desk.paste() sees foreign_read -> sleeps extended settle (>=0.5s) and NEVER sends a duplicate Ctrl+V
    sleeps, keys = [], []
    monkeypatch.setattr(uia.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(uia.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: keys.append(spec))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 42)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda s: None)

    class ForeignReadEv:
        foreign_read = True

        def wait(self, timeout):
            return True

    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda text, target_pid=0: ForeignReadEv())
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = lambda h: None
    d._reset_wake = lambda h=None: None
    d.paste("formula()", hwnd=9)
    assert keys == ["ctrl+v"]  # never double-pastes
    assert any(s >= 0.5 for s in sleeps)  # extended settle floor instead of 0.12s


def test_occlusion_keeper_cross_session_lease_suppresses_hide_while_peer_alive(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia

    posted = []
    alive = {99999: True}
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(winhands.winapi, "_alive_pid", lambda pid: alive.get(pid, False))
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(
        PostMessageW=lambda h, m, wp, lp: posted.append((h, m, wp, lp)) or 1,
        PostThreadMessageW=lambda *a: 1,
    ))
    peer_lease = tmp_path / "occ-99999.lease"
    peer_lease.write_text("1.0", encoding="utf-8")

    occ = winhands.parking.OcclusionKeeper()
    occ._active, occ._host, occ._sentinel = True, 200, 201
    occ._write_lease()
    assert (tmp_path / f"occ-{winhands.desk_apps.os.getpid()}.lease").exists()

    # While peer 99999 is alive, release() drops our lease but MUST NOT broadcast EVENT_OBJECT_HIDE
    occ.release()
    assert not (tmp_path / f"occ-{winhands.desk_apps.os.getpid()}.lease").exists()
    assert posted == []

    # Once peer dies, stale peer lease is pruned and release() DOES broadcast EVENT_OBJECT_HIDE
    alive[99999] = False
    occ._active = True
    occ._write_lease()
    occ.release()
    assert not peer_lease.exists()
    assert posted == [(200, winhands.parking._OCC_WM_HIDE, 0, 201)]


def test_ensure_ghost_parks_covered_chromium_offscreen_nonoverlapping_and_reveals(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    swp, placements, occ_ev = [], [], []
    rects = {
        77: (0, 0, 1920, 1080),
        9: (-9, -9, 1929, 1029),
        10: (-16000, 0, -14080, 1020),  # another session already parked at -16000!
    }
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 123)
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: h == 9)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [77, 9, 10])
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def fake_wrect(h, r):
        if h not in rects:
            return 0
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 0, IsZoomed=lambda h: 1,
        GetForegroundWindow=lambda: 77, GetWindowRect=fake_wrect,
        GetWindowPlacement=lambda h, p: 1,
        SetWindowPlacement=lambda h, p: placements.append((h, p._obj.showCmd)) or 1,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: swp.append((h, after, x, y, w, hp, fl)) or 1,
        GetWindowLongW=lambda h, idx: 0x01000000 if idx == -16 else 0,
        SetWindowLongW=lambda h, idx, v: 0, ShowWindow=lambda h, c: 1,
    ))

    class FakeOcc:
        active = False

        def acquire(self, pulse=True, follow_ms=80):
            self.active = True
            occ_ev.append(("acquire", pulse, follow_ms))
            return True

        def release(self):
            self.active = False

    d = object.__new__(uia.Desk)
    d.ghosts, d._occluded_ghosts, d._occluded_rects, d._occluded_above = {}, set(), {}, {}
    d._awake_bg, d.parked = set(), {}
    d.parker = SimpleNamespace(start=lambda: None, stop=lambda: None)
    d.occlusion = FakeOcc()
    d.last_ghost_use = 0.0

    assert d.ensure_ghost(9) is True
    assert 9 in d.ghosts and 9 in d._occluded_ghosts
    assert placements == []  # atomic SetWindowPos only (no SW_SHOWNOACTIVATE flash!)
    assert swp and swp[-1][1] == 1 and swp[-1][2] <= -18000  # staggered off-screen away from hwnd 10 at -16000!
    assert d._occluded_above[9] == {77}


def test_focus_guard_min_event_reveals_occluded_ghost_even_when_not_self_user(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    revealed = []
    g = object.__new__(winhands.focus.FocusGuard)
    g.until = float("inf")
    g.user = 50  # Velox on monitor 1
    g.target = 9
    g.hwnds = {9}
    g.trace = []
    g.on_minimize = lambda h: None
    g.on_reveal = lambda h: revealed.append(h)
    g.on_visibility = None
    g.desk = SimpleNamespace(_win_hwnd=9, ghosts={9: object()}, detached={}, _driven_hwnds=set(),
                             _occluded_ghosts={9}, _is_internal_min=lambda h: False)
    # Covering Chrome (77) on monitor 2 is minimized while Velox (50) is self.user -> MUST trigger on_reveal!
    g._min_event(0, 0x0016, 77, 0, 0, 0, 0)
    assert revealed == [77]


def test_scroll_if_clipped_and_action_target_tree_item_label_child(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    scrolled_els, selected_els, clicks = [], [], []
    lbl_rect = [-400, -372]  # initially above viewport [380, 980]
    row_rect = [40, -400, 320, 1800]  # parent spans all descendants across the viewport!

    class FakeEl:
        def __init__(self, tag, box):
            self.tag, self.box = tag, box

        @property
        def CurrentBoundingRectangle(self):
            return SimpleNamespace(left=self.box[0], top=self.box[1], right=self.box[2], bottom=self.box[3])

    lbl_el = FakeEl("lbl", [60, -400, 280, -372])
    row_el = FakeEl("row", row_rect)

    def make_ctl(r):
        el = r["el"]

        def do_scroll(waitTime=0.5):
            scrolled_els.append(el.tag)
            if el.tag == "lbl":
                lbl_el.box[:] = [60, 420, 280, 444]
                row_el.box[:] = [40, 420, 320, 2620]

        return SimpleNamespace(
            GetScrollItemPattern=lambda: SimpleNamespace(ScrollIntoView=do_scroll),
            GetSelectionItemPattern=lambda: SimpleNamespace(Select=lambda waitTime=0: selected_els.append(el.tag)),
        )

    rec = {
        "hwnd": 9, "role": "tree item", "name": "FP_ContenedorPelotas",
        "rect": tuple(row_rect), "clip_y": (380, 980), "win_origin": (0, 0), "el": row_el,
        "children": [{"role": "edit", "name": "FP_ContenedorPelotas", "rect": (60, -400, 280, -372), "el": lbl_el}],
    }
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "notify_click", lambda *a: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, **kw: clicks.append((x, y)))

    d = object.__new__(uia.Desk)
    d._ctl = make_ctl
    d._live = lambda r: {"role": "tree item", "name": r["name"], "rect": tuple(row_el.box), "win_origin": (0, 0)}
    d.flat = {9: []}
    d._id = lambda i, n, r: 198
    d._checked = lambda i: (rec, d._live(rec))
    d._reset_wake = lambda h=None: None

    # 1. _scroll_if_clipped scrolls lbl_el (header child), NOT the 2200px parent container!
    live0 = d._live(rec)
    live1 = d._scroll_if_clipped(rec, live0, -386)
    assert scrolled_els == ["lbl"]
    assert live1["rect"][1] == 420

    # 2. If scrolling still cannot bring header into viewport, action(id, "select") falls back to UIA Select()
    scrolled_els.clear()
    row_el.box[:] = [40, -400, 320, 1800]
    lbl_el.box[:] = [60, -400, 280, -372]
    d._ctl = lambda r: SimpleNamespace(
        GetScrollItemPattern=lambda: SimpleNamespace(ScrollIntoView=lambda waitTime=0.5: scrolled_els.append(r["el"].tag)),
        GetSelectionItemPattern=lambda: SimpleNamespace(Select=lambda waitTime=0: selected_els.append("selected")),
    )
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 77)
    d.action(198, "select")
    assert selected_els == ["selected"] and clicks == []


def test_set_value_replaces_type_passes_retry_rec_and_paste_handles_double_timeout(monkeypatch):
    import itertools
    from types import SimpleNamespace
    from winhands import uia

    # 1. set_value passes replace=True and _retry_rec=(rec, live) to paste (never appends!)
    paste_calls = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    rec = {"hwnd": 9, "role": "edit", "name": "Formula", "rect": (100, 100, 900, 140), "settable": True}
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._reset_wake = lambda h=None: None
    d._id = lambda i, n, r: 10
    d._checked = lambda i: (rec, rec)
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._focus_edit = lambda r, lv, h, click=False: True
    d.paste = lambda text, **kw: paste_calls.append((text, kw))
    d._holds_all = lambda h, text: True
    d.resolve = lambda: SimpleNamespace(NativeWindowHandle=9)

    d.set_value(10, "If(a; 1; 2)\nSet(x; 3)")
    assert paste_calls[-1][1].get("replace") is True
    assert paste_calls[-1][1].get("_retry_rec") == (rec, rec)

    # 2. type(long_text, id=...) passes _retry_rec=(rec, live), and type(long_text) without id routes len>20 to paste
    paste_calls.clear()
    d.type("1234567890123456789012345", id=10)
    assert paste_calls[-1][1].get("_retry_rec") == (rec, rec)
    paste_calls.clear()
    d.type("1234567890123456789012345")
    assert len(paste_calls) == 1

    # 3. paste() double-timeout on single-line settable rec falls back to _set_text; multiline raises RuntimeError
    set_texts = []
    ticks = itertools.count(0.0, 1.5)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **k: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 42)

    class NeverRead:
        def wait(self, timeout):
            return False

    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda text, target_pid=0: NeverRead())
    d2 = object.__new__(uia.Desk)
    d2.stop = lambda: None
    d2.lock_window = lambda h: None
    d2._reset_wake = lambda h=None: None
    d2._focus_edit = lambda r, lv, h, click=False: True
    d2._set_text = lambda r, t: set_texts.append((r["name"], t))
    d2.paste("H1-K1 antecedentes PMO", hwnd=9, _retry_rec=(rec, rec))
    assert set_texts == [("Formula", "H1-K1 antecedentes PMO")]

    import pytest
    with pytest.raises(RuntimeError, match="clipboard"):
        d2.paste("line1\nline2", hwnd=9, _retry_rec=(rec, rec))


def test_after_action_ignores_same_pid_other_window_popups_and_non_modal_flyouts(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    # Chrome 395132 (agent) & Chrome 16975934 (user foreground) share PID=500.
    # 6228110 "Editar marcador" is owned by 16975934; 592162 "Historial de descargas" is non-modal owned by 395132;
    # 700001 "#32770" Save dialog is modal owned by 395132.
    owners = {6228110: 16975934, 592162: 395132, 700001: 395132}
    modals = {6228110: False, 592162: False, 700001: True}
    classes = {395132: "Chrome_WidgetWin_1", 16975934: "Chrome_WidgetWin_1", 6228110: "Chrome_WidgetWin_1",
               592162: "Chrome_WidgetWin_1", 700001: "#32770"}
    tops = [[395132, 16975934, 6228110, 592162]]

    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: list(tops[0]))
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: f"Win{h}")
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: modals.get(h, False))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: classes.get(h, "Chrome_WidgetWin_1"))
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 500)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: owners.get(h, h),
        GetWindow=lambda h, cmd: owners.get(h, 0),
        GetForegroundWindow=lambda: 16975934,
        IsWindow=lambda h: 1,
    ))

    d = object.__new__(uia.Desk)
    d.win = _Win(395132, "Power Apps")
    d.before = {395132, 16975934}
    d.hidden = set()
    d.acted = True
    d.canvas = {}
    d.check_ghosts = lambda: None
    d._alive = lambda w: True
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: _Win(h, f"Win{h}"))
    d.observe = lambda target=None, mode="tree": {"text": f"obs {d.win.NativeWindowHandle} {mode}"}

    # 1. Both "Editar marcador" (user Chrome) and non-modal download flyout MUST be ignored!
    res = d.after_action()
    assert d.win.NativeWindowHandle == 395132 and "diff" in res

    # 2. Modal #32770 dialog owned by 395132 IS still adopted!
    d.acted = True
    tops[0] = [395132, 16975934, 6228110, 592162, 700001]
    res2 = d.after_action()
    assert d.win.NativeWindowHandle == 700001 and "obs 700001" in res2


def test_scroll_ignores_dynamic_container_name_and_id_refreshes_moved_element(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    # 1. scroll() on a group whose Name mutated dynamically does NOT raise StaleTarget
    scrolled = []
    rec = {"hwnd": 9, "role": "group", "name": "Old visible text", "rect": (0, 200, 300, 900),
           "win_origin": (0, 0), "scrollable": True}
    d = object.__new__(uia.Desk)
    d._id = lambda i, n, r: 107
    d._rec = lambda i: rec
    d._live = lambda r: {"role": "group", "name": "New scrolled text", "rect": (0, 200, 300, 900), "win_origin": (0, 0)}
    d._reset_wake = lambda h=None: None
    d._ctl = lambda r: SimpleNamespace(GetScrollPattern=lambda: SimpleNamespace(
        VerticallyScrollable=True, Scroll=lambda h, v, waitTime: scrolled.append((h, v))))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 77)
    d.scroll(107, dir="down", n=3)
    assert scrolled == [(2, 3)]

    # 2. _id() refreshes with fresh=True when the cached element moved >4px!
    finds = []
    rec_btn = {"hwnd": 9, "role": "button", "name": "Guardar", "rect": (100, 100, 180, 130), "win_origin": (0, 0)}
    d2 = object.__new__(uia.Desk)
    d2.reg = SimpleNamespace(rec={48: rec_btn})
    d2._live = lambda r: {"role": "button", "name": "Guardar", "rect": (100, 150, 180, 180), "win_origin": (0, 0)}

    def fake_find(role=None, name=None, raw=False, fresh=False):
        finds.append(fresh)
        return [99] if fresh else [48]

    d2.find = fake_find
    assert d2._id(None, "Guardar", "button") == 99
    assert finds == [False, True]


def test_ensure_ready_and_snap_wait_past_occ_cycle_gap_before_returning(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    timeline = []
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: timeline.append(("sleep", s)))

    class FakeOcc:
        active = True

        def cycle(self, gap_ms=45, follow_ms=100):
            timeline.append(("cycle", gap_ms, follow_ms))
            return True

    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg, d._occ_dirty = {9: object()}, set(), {9}
    d.occlusion = FakeOcc()
    d.lock_window = lambda h: None
    d.ensure_ghost = lambda h: True

    # 1. ensure_ready() sleeps >= 0.08s after occ.cycle(gap_ms=45) so PrintWindow never runs in the HIDE gap
    d.ensure_ready(9)
    assert timeline[0] == ("cycle", 45, 100)
    assert any(ev[0] == "sleep" and ev[1] >= 0.08 for ev in timeline)

    # 2. _snap() also sleeps >= 0.08s after occ.cycle(gap_ms=45) AND re-walks _tree() afterward
    timeline.clear()
    d._occ_dirty = {9}
    d.flat = {}
    d.reg = SimpleNamespace(assign=lambda h, flat: None)
    d._wake_page = lambda h, m: False
    d._popups = lambda w: []
    d._tree = lambda w, g: timeline.append(("tree", g)) or {
        "role": "window", "name": "Brave", "rect": (0, 0, 1000, 800), "children": [], "rid": (1,),
    }
    d._snap(SimpleNamespace(NativeWindowHandle=9))
    assert timeline == [("tree", True), ("cycle", 45, 100), ("sleep", 0.09), ("tree", True)]


def test_reveal_unoccluded_prunes_closed_windows_so_focus_guard_never_spin_fires(monkeypatch):
    import threading
    from types import SimpleNamespace
    from winhands import uia

    alive = {10, 12}
    monkeypatch.setattr(winhands.winapi, "_rect_covered", lambda orig, only=None, target_hwnd=0: 10 in (only or ()))
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1 if h in alive else 0,
        IsWindowVisible=lambda h: 1 if h in alive else 0,
        IsIconic=lambda h: 0,
    ))

    d = object.__new__(uia.Desk)
    d._ghost_lock = threading.RLock()
    d.ghosts = {9: object()}
    d._occluded_ghosts = {9}
    d._occluded_rects = {9: (0, 0, 1920, 1080)}
    d._occluded_above = {9: {10, 12}}
    d.unghost = lambda *a, **k: (_ for _ in ()).throw(AssertionError("still covered by hwnd 10"))

    # Window 12 closes while window 10 still covers the browser -> reveal_unoccluded keeps 9 ghosted AND prunes 12!
    alive.remove(12)
    d.reveal_unoccluded(0)
    assert 9 in d._occluded_ghosts
    assert d._occluded_above[9] == {10}


def test_paste_runtime_error_preserves_omnibox_vtext_fallback_and_replace_false_safety(monkeypatch):
    import itertools
    from types import SimpleNamespace
    import pytest
    from winhands import uia

    # 1. Omnibox type(): if paste() raises RuntimeError, cleanly falls back to inputs.vtext(want)
    vtexts = []
    rec_ab = {"hwnd": 9, "role": "edit", "name": "Barra de direcciones y de búsqueda", "rect": (100, 50, 800, 80)}
    d = object.__new__(uia.Desk)
    d.acted = False
    d._id = lambda i, n, r: 5
    d._checked = lambda i: (rec_ab, rec_ab)
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._reset_wake = lambda h=None: None
    d._ctl = lambda r: None  # even when ctl_ab is None, paste RuntimeError must trigger vtext fallback!
    d.paste = lambda text, **kw: (_ for _ in ()).throw(RuntimeError("paste timed out"))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(uia.inputs, "notify_move", lambda *a: None)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **k: None)
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **k: None)
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: vtexts.append((s, hwnd)))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d.type("https://example.com", id=5)
    assert vtexts == [("https://example.com", 9)]

    # 2. paste(replace=False, _retry_rec=(rec_nonempty, live)): retry MUST NOT send ctrl+a,
    #    and double-timeout MUST raise RuntimeError instead of wiping existing field text via _set_text!
    vkeys, set_texts = [], []
    ticks = itertools.count(0.0, 1.5)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: vkeys.append(k))
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 42)
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda text, target_pid=0: SimpleNamespace(wait=lambda t: False))

    rec_nonempty = {"hwnd": 9, "role": "edit", "name": "Formula", "value": "existing text",
                    "rect": (100, 100, 900, 140), "settable": True}
    d2 = object.__new__(uia.Desk)
    d2.stop = lambda: None
    d2.lock_window = lambda h: None
    d2._reset_wake = lambda h=None: None
    d2._focus_edit = lambda r, lv, h, click=False: True
    d2._set_text = lambda r, t: set_texts.append((r["name"], t))

    with pytest.raises(RuntimeError, match="clipboard"):
        d2.paste(" appended text", hwnd=9, replace=False, _retry_rec=(rec_nonempty, rec_nonempty))
    assert "ctrl+a" not in vkeys and "backspace" not in vkeys
    assert set_texts == []


def test_scroll_if_clipped_ancestor_scroll_pattern_handles_offscreen_origin_shift(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    scrolled = []
    # Snapshot taken on screen (win_origin=(0, 0)); before click(), window parked off-screen to (-16000, 0)
    anc = {"hwnd": 9, "role": "group", "name": "TreePane", "rect": (20, 380, 340, 980), "scrollable": True}
    rec = {"hwnd": 9, "role": "tree item", "name": "Row1", "rect": (40, -100, 300, -70),
           "clip_y": (380, 980), "win_origin": (0, 0), "el": None, "children": []}
    live = {"role": "tree item", "name": "Row1", "rect": (-15960, -100, -15700, -70), "win_origin": (-16000, 0)}

    def do_scroll(h_amt, v_amt, waitTime=0.5):
        scrolled.append((h_amt, v_amt))
        live["rect"] = (-15960, 420, -15700, 450)

    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    d = object.__new__(uia.Desk)
    d.flat = {9: [anc]}
    d._live = lambda r: dict(live)
    d._ctl = lambda r: SimpleNamespace(
        GetScrollItemPattern=lambda: None,
        GetScrollPattern=lambda: SimpleNamespace(VerticallyScrollable=True, Scroll=do_scroll),
    )

    out = d._scroll_if_clipped(rec, live, -85)
    assert scrolled == [(2, 1)]
    assert out["rect"] == (-15960, 420, -15700, 450)


def test_field_holds_accepts_reformatting_but_never_mixed_or_lost_text():
    from winhands.tree import field_holds
    assert field_holds("412", "412") and field_holds("If(a;\u00a0b)", "If(a; b)") and field_holds("", "")
    assert field_holds("1.234.567", "1234567")             # separators added by the page
    assert field_holds("$1,000.00", "1000") and field_holds("1.000,00 \u20ac", "1000")
    assert field_holds("100000", "1000") is False and field_holds("$10,000.00", "1000") is False
    assert field_holds("27412", "412") is False            # old text left in front (the real failure)
    assert field_holds("41", "412") is False and field_holds("5", "-5") is False and field_holds("", "x") is False
    long = "If(\n" + "  Notify(a);\n" * 60 + ")"
    assert field_holds(long[:500], long) is True           # Chromium shows only 500 characters
    assert field_holds("viejo" + long[:495], long) is False and field_holds("", long) is None


def _field_desk(monkeypatch, value, keys):
    """A Desk on a fake Chromium field; `keys(state, spec)` is what the page does with ctrl+a / backspace / text."""
    from types import SimpleNamespace
    from winhands import uia
    st = {"v": value, "focus": True, "log": []}

    class Ctl:
        IsPassword = False
        HasKeyboardFocus = property(lambda s: st["focus"])
        NativeWindowHandle = 0

        def GetValuePattern(self):
            return SimpleNamespace(Value=st["v"])

    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._ctl = lambda rec: Ctl()
    rec = {"hwnd": 9, "role": "edit", "name": "Ancho", "rect": (0, 0, 100, 30), "settable": True, "value": value}
    d._id = lambda i, n, r: 1
    d._checked = lambda i: (rec, rec)
    d._live = lambda r: rec
    d._scroll_if_clipped = lambda r, live, cy, force=False: live
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_is_occluded", lambda h, ghost=False: False)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **k: st["log"].append("click"))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, hwnd=None, **k: (st["log"].append(spec), keys(st, spec)))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: (st["log"].append(s), keys(st, ("text", s))))
    return d, st


def _page(lose_ctrl_a=0):
    left, sel = [lose_ctrl_a], [False]

    def keys(st, k):
        if k == "ctrl+a":
            sel[0] = left[0] <= 0
            left[0] -= 1
        elif k == "backspace":
            st["v"], sel[0] = "" if sel[0] else st["v"][:-1], False
        elif isinstance(k, tuple):
            st["v"] += k[1]
    return keys


def test_set_value_repairs_a_lost_ctrl_a_and_raises_when_it_cannot(monkeypatch):
    import pytest
    d, st = _field_desk(monkeypatch, "272", _page(lose_ctrl_a=1))
    d.set_value(1, "412")
    assert st["v"] == "412"                                # was "27412", without a word
    d, st = _field_desk(monkeypatch, "2720000", _page(lose_ctrl_a=9))
    with pytest.raises(RuntimeError, match="was not written"):
        d.set_value(1, "412")
    assert "412" not in st["v"]
    d, st = _field_desk(monkeypatch, "272", _page())
    d.set_value(1, "")
    assert st["v"] == "" and st["log"].count("ctrl+a") == 1


def test_no_key_is_sent_to_a_field_without_focus(monkeypatch):
    import pytest
    from winhands import uia
    d, st = _field_desk(monkeypatch, "272", _page())
    st["focus"] = False
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: pytest.fail("clipboard touched"))
    for act in (lambda: d.set_value(1, "412"), lambda: d.copy(1), lambda: d.paste("x", id=1, replace=True)):
        with pytest.raises(winhands.common.FocusFailed):
            act()
    assert set(st["log"]) == {"click"} and st["v"] == "272"


def test_rows_keep_their_controls_and_the_items_past_the_cap():
    from winhands import uia
    rows = [n("data item", f"Fila {i}", rid=(i, 0), children=[
        n("text", "x", rid=(i, 1)), n("edit", "Tipo", value="Carpeta", rid=(i, 2)),
        n("button", "Aprobar", rid=(i, 3)), n("check box", "Sel", checked="off", rid=(i, 4))]) for i in range(30)]
    tree = winhands.tree.collapse_lists(n("table", "Galeria", rid=(99,), children=rows))
    flat = winhands.tree.all_nodes(tree)
    d = object.__new__(uia.Desk)
    assert len(d._match(flat, "check box", None)) == 30    # was 0
    hits = d._match(flat, None, "Aprobar")
    assert hits[0]["role"] == "button" and not d._match(flat, "edit", None)   # read-only cells stay text
    assert d._match(flat, "data item", "Fila 29")          # was cut at 25
    reg = winhands.tree.Registry()
    reg.assign(1, flat)
    line = winhands.tree.render(tree, reg).splitlines()[1]
    assert '· x · Carpeta {' in line and 'button "Aprobar"; ' in line and 'check box "Sel" (unchecked)}' in line
    assert "Fila 29" not in winhands.tree.render(tree, reg)


def test_a_merged_text_line_is_not_stale():
    from winhands import uia
    t = prune(n("window", "W", children=[n("text", "Uno"), n("text", "Dos")]), win_area=1)[0]["children"][0]
    assert t["name"] == "Uno · Dos"
    live = {"role": "text", "name": "Uno", "rect": t["rect"]}
    assert winhands.tree.stale_reason(t, live) is None
    assert "name changed" in winhands.tree.stale_reason(t, {**live, "name": "Tres"})


def test_a_window_of_the_same_browser_never_becomes_the_target_by_itself(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    owner, claimed = {30: 10}, set()
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 500)
    cls = ["Chrome_WidgetWin_1"]
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: cls[0])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: f"W{h}")
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [10, 20, 30])
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetWindow=lambda h, c: owner.get(h, 0),
                                                     GetAncestor=lambda h, f: owner.get(h, h)))
    d = object.__new__(uia.Desk)
    d.locks = SimpleNamespace(other_active=lambda h: h in claimed)
    d.hidden, d.win, d._seen_at_mark = set(), _Win(10, "Studio"), frozenset({10})
    assert d._not_ours(20, 10) and not d._not_ours(30, 10)  # one more browser window / our own dialog
    assert "hwnd=20" in d._skipped_windows() and "hwnd=30" not in d._skipped_windows()
    cls[0] = "Notepad"
    assert not d._not_ours(20, 10)                          # other apps keep following their new window
    claimed.add(20)
    assert d._not_ours(20, 10)                              # unless another session works there


def test_browser_close_button_needs_confirm_and_comes_after_the_page(monkeypatch):
    import pytest
    from winhands import uia
    page, frame = n("button", "Cerrar", frame=False), n("button", "Cerrar", frame=True)
    d = object.__new__(uia.Desk)
    assert d._match([frame, page], None, "cerrar") == [page, frame]
    rec = {**frame, "hwnd": 9}
    d.stop, d.confirmed = (lambda: None), False
    d._id, d._checked = (lambda i, a, b: 1), (lambda i: (rec, rec))
    d._is_strip_tab = lambda h, y: True
    with pytest.raises(winhands.common.GuardBlocked, match="browser's own button"):
        d.click(1)


def test_file_dialog_button_is_pressed_again_only_when_nothing_happened(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import uia
    state, posts = ["open"], []
    monkeypatch.setattr(winhands.winapi, "_dialog_state", lambda h: state[0])
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetDlgCtrlID=lambda b: b))
    react = [True]

    def post(h, m, w, l):
        posts.append((m, w))
        if react[0]:
            state[0] = "closed"
    monkeypatch.setattr(uia.inputs, "_u32", SimpleNamespace(PostMessageW=post, SendMessageTimeoutW=lambda *a: 1))
    go = lambda press, b=1: winhands.winapi._press_dialog_button(5, b, press, "Guardar", wait=0.02)
    go(lambda: state.__setitem__(0, "closed"))             # it worked: once
    assert posts == []
    state[0] = "open"
    go(lambda: None)                                       # lost click: Enter's command
    assert posts == [(0x0111, 1)] and state[0] == "closed"
    state[0], react[0] = "open", False
    with pytest.raises(winhands.common.DialogIgnored):
        go(lambda: None)
    posts.clear()
    go(lambda: None, b=2)                                  # Cancelar and the rest: untouched
    assert posts == []


# --- the user picks a window winhands works on: it must come to the front, and go back to the background on minimize ---

def _pick_guard(monkeypatch, **kw):
    """Guard whose parked window 9 is about to be picked with the cursor on the taskbar (1)."""
    from winhands import uia
    g, gave = _guard(monkeypatch, under_cursor=1, **kw)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "app.exe")
    winhands.winapi._u32.GetForegroundWindow = lambda: 9
    winhands.winapi._u32.IsIconic = lambda h: 0
    summoned = []
    g.on_summon = summoned.append
    return g, gave, summoned


def test_pick_from_taskbar_brings_the_window_when_nothing_was_in_front(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, fg_user=0, idle=0.05)  # they had just minimized it
    g.check(9)
    assert summoned == [9] and gave == [] and g.user == 9


def test_pick_from_taskbar_brings_the_window_when_the_users_was_minimized(monkeypatch):
    from winhands import uia
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    winhands.winapi._u32.IsIconic = lambda h: h == 77
    g.check(9)
    assert summoned == [9] and gave == [] and g.user == 9


def test_pick_from_taskbar_counts_when_the_event_arrives_late_or_the_guard_rests(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, idle=1.2)               # loaded PC
    g.check(9)
    assert summoned == [9] and gave == []
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    g.until = 0.0
    g.check(9)
    assert summoned == [9]


def test_parked_window_activated_by_windows_after_a_minimize_is_not_a_pick(monkeypatch):
    from winhands import uia
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    winhands.winapi._u32.IsIconic = lambda h: h == 77
    g._min_event(0, 0x16, 77, 0, 0, 0, 0)                                # the user minimized their own window
    g.check(9)
    assert summoned == [] and g.user == 0


def test_picking_the_window_right_after_minimizing_it_is_a_pick(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, fg_user=9, idle=0.05)
    minimized = []
    g.on_minimize, g.desk._win_hwnd = minimized.append, 9
    g.desk.ghosts = {}
    g._min_event(0, 0x16, 9, 0, 0, 0, 0)
    assert minimized == [9]
    g.desk.ghosts = {9: None}                                            # winhands parked it
    g.user, g.prev = 0, 1
    g.check(9)                                                           # it came up by itself: that click put it away
    assert summoned == []
    g._user_min_t -= 0.1                                                 # the clock of Python 3.12 moves every 15 ms
    _clicked_taskbar(g)
    g.prev = 1
    g.check(9)                                                           # and now they want it back at once
    assert summoned == [9]


def test_a_parked_window_minimized_while_the_guard_rests_is_not_forgotten(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, idle=9.0)
    minimized = []
    g.on_minimize, g.until = minimized.append, 0.0
    g._min_event(0, 0x16, 9, 0, 0, 0, 0)
    assert minimized == [9]                                              # or Windows would open it off-screen
    g._min_event(0, 0x16, 78, 0, 0, 0, 0)
    assert minimized == [9] and summoned == []


def test_a_parked_window_that_shows_a_sliver_is_given_to_the_user_or_put_away(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    d, moved, front = object.__new__(uia.Desk), [], [5]
    d._ghost_lock, d.ghosts = uia.threading.RLock(), {5: None, 6: None}
    monkeypatch.setattr(winhands.parking, "_is_stray", lambda h: h == 5)
    d._offscreen_slot = lambda h, w: -16000

    def rect(h, p):
        p._obj.left, p._obj.right = CORNER[0], CORNER[2]
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: front[0], GetWindowRect=rect,
                                                     GetAncestor=lambda h, k: h,
                                                     SetWindowPos=lambda *a: moved.append(a) or 1))
    idle, told = [0.5], []
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: idle[0])
    monkeypatch.setattr(winhands.focus, "_told_picked", lambda h, secs=5.0: h in told)
    assert d.picked_slivers() == [5] and moved == []                     # in front: they opened it
    idle[0] = 60.0
    assert d.picked_slivers() == [] and moved == []                      # nobody is there: it activated itself
    told.append(5)
    assert d.picked_slivers() == [5] and moved == []
    front[0], idle[0] = 0, 0.5
    assert d.picked_slivers() == [] and moved == []                      # the front is changing hands: look later
    front[0] = 77
    assert d.picked_slivers() == []
    assert moved == [(5, 1, -16000, 0, 0, 0, 0x0011)]                    # nobody did: off-screen, without the focus


def test_a_covered_window_that_the_user_minimized_stays_minimized(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    for cmd, big in ((1, 0), (3, 2)):
        d, shown = object.__new__(uia.Desk), []
        d._ghost_lock, d.ghosts = uia.threading.RLock(), {9: _placement((10, 20, 810, 620), cmd)}
        d._occluded_ghosts, d._occluded_rects, d._occluded_above = {9}, {9: (10, 20, 810, 620)}, {9: {77}}
        d._other_session, d._unpark, d._leave_popups = (lambda h: None), (lambda h: None), (lambda h: None)
        monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
            IsWindow=lambda h: 1, GetForegroundWindow=lambda: 77, ShowWindow=lambda h, c: shown.append(c),
            SetWindowPlacement=lambda h, p: shown.append((p._obj.showCmd, p._obj.flags & 2)),
            SetWindowPos=lambda *a: shown.append("moved")))
        d.put_away(9)
        assert shown == [7, (7, big)] and not d.ghosts and not d._occluded_ghosts
        d.put_away(9)
        assert len(shown) == 2                                           # not parked: nothing to do


def test_taskbar_click_that_minimizes_a_parked_foreground_window_shows_it(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    minimized = []
    g.on_minimize = minimized.append
    g.prev = 9                                                           # it had the foreground, off-screen
    g._min_event(0, 0x16, 9, 0, 0, 0, 0)
    assert summoned == [9] and minimized == []
    g.desk.ghosts.clear()                                                # on screen now: minimizing it parks it again
    g.desk._win_hwnd = 9
    g._min_event(0, 0x16, 9, 0, 0, 0, 0)
    assert summoned == [9] and minimized == [9]


def _placement(rc, cmd=2, flags=0):
    from winhands import uia
    p = uia.ctypes.wintypes.POINT(-1, -1)
    return winhands.winapi._WP(uia.ctypes.sizeof(winhands.winapi._WP), flags, cmd, p, p, uia.ctypes.wintypes.RECT(*rc))


def _rc(wp):
    return wp.rcNorm.left, wp.rcNorm.top, wp.rcNorm.right, wp.rcNorm.bottom


def test_saved_position_off_the_screen_never_comes_back_as_a_sliver(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace())
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1040))
    for bad in ((-1884, 13, 38, 1043), (-16000, 0, -14078, 1030)):
        wp = winhands.parking._sane_placement(_placement(bad, cmd=1))
        assert wp.flags & 2 and wp.showCmd == 3 and winhands.winapi._on_screen(_rc(wp))
    small = winhands.parking._sane_placement(_placement((-16000, 0, -15400, 400)))    # a small window keeps its size
    assert not small.flags & 2 and _rc(small) == (660, 320, 1260, 720)
    for good in ((0, 13, 1560, 850), (-700, 100, 500, 900), (10, 10, 60, 40)):
        assert _rc(winhands.parking._sane_placement(_placement(good))) == good


def _far_window(monkeypatch, tmp_path, iconic=False):
    """Window 9 parked at -16000; SetWindowPlacement moves it. -> (desk, state)"""
    from types import SimpleNamespace
    from winhands import uia
    st = {"rect": (-16000, 0, -14078, 1030), "fg": 9, "shown": []}

    def rect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = st["rect"]
        return 1

    def place(h, p):
        st["shown"].append(p._obj.showCmd)
        st["rect"] = (-9, -9, 1929, 1049) if p._obj.showCmd == 3 else _rc(p._obj)
        return 1

    def read(h, p):
        p._obj.rcNorm = uia.ctypes.wintypes.RECT(-16000, 0, -14078, 1030)
        return 1
    monkeypatch.setattr(winhands.winapi, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1040))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1040))
    monkeypatch.setattr(winhands.winapi, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 0, GetWindowRect=rect, SetWindowPlacement=place,
        GetWindowPlacement=read, GetForegroundWindow=lambda: st["fg"], ShowWindow=lambda h, c: st["shown"].append(c)))
    d = object.__new__(uia.Desk)
    d.ghosts, d.parked = {}, {}
    return d, st


def test_window_parked_by_another_session_is_shown_when_picked(monkeypatch, tmp_path):
    from winhands import uia
    d, st = _far_window(monkeypatch, tmp_path)
    assert d.show_on_screen(9) is True                                   # nobody remembers where it was
    assert st["shown"] == [3]
    d, st = _far_window(monkeypatch, tmp_path)
    (tmp_path / "ghosts-1.json").write_text(winhands.desk_browser.json.dumps({"9": [0, 2, 0, 0, 0, 0, 100, 50, 1300, 900]}), encoding="utf-8")
    assert d.show_on_screen(9) is True and st["rect"] == (100, 50, 1300, 900)
    st["shown"].clear()
    assert d.show_on_screen(9) is True and st["shown"] == []             # already on screen: left alone


def test_ensure_ghost_adopts_a_window_another_session_parked(monkeypatch, tmp_path):
    from winhands import uia
    d, st = _far_window(monkeypatch, tmp_path)
    (tmp_path / "ghosts-1.json").write_text(winhands.desk_browser.json.dumps({"9": [2, 2, 0, 0, 0, 0, 100, 50, 1300, 900]}), encoding="utf-8")
    assert d.ensure_ghost(9) is True
    assert _rc(d.ghosts[9]) == (100, 50, 1300, 900) and d.ghosts[9].flags & 2 and st["shown"] == []
    d.unghost(9, minimize=False)
    assert st["shown"] == [3]


def test_release_leaves_alone_a_window_the_user_is_looking_at(monkeypatch, tmp_path):
    d, st = _far_window(monkeypatch, tmp_path)
    d.ghosts[9] = _placement((100, 50, 1300, 900))
    st["rect"] = (-9, -9, 1929, 1049)                                    # brought back through another session
    d.unghost(9, minimize=True)
    assert st["shown"] == [] and 9 not in d.ghosts


def test_background_app_gives_the_screen_back_past_the_foreground_lock(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    fg = [9]
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda *a: None)
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "x")
    monkeypatch.setattr(winhands.parking, "_user_window", lambda h: True)
    monkeypatch.setattr(winhands.focus, "_give_foreground", lambda h: False)         # refused by Windows
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: 1, IsIconic=lambda h: 1,
                                                      GetForegroundWindow=lambda: fg[0]))
    d = object.__new__(uia.Desk)
    got = []
    d.reclaim = lambda h: got.append(h) or fg.__setitem__(0, h) or True
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: 9)
    assert "behind the user's window" in d._keep_front(77, 9, {77, 78}) and got == [77]
    fg[0] = 78                                                            # the user went to another window of theirs
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: 0.1)
    assert "behind the user's window" in d._keep_front(77, 9, {77, 78}) and got == [77]


def test_write_checked_waits_for_the_front_to_settle_and_tries_a_third_time(monkeypatch):
    from winhands import uia
    d = object.__new__(uia.Desk)
    held, steady, wrote = ["272"], [], []
    d._read_value = lambda rec: held[0]
    d._live = lambda rec: rec
    d._require_focus = lambda *a: True
    d._steady_front = lambda: steady.append(1)
    d._settled = lambda rec, text, before: (held[0] == text, held[0])

    def write():
        wrote.append(1)
        held[0] = {1: "2724", 2: "27241"}.get(len(wrote), "412")          # keys lost while windows fight for the front
    d._write_checked({"role": "edit", "name": "Ancho"}, 9, "412", write)
    assert held[0] == "412" and len(wrote) == 3 and len(steady) == 2


def test_paste_replace_keeps_the_field_when_the_clipboard_is_busy(monkeypatch):
    import contextlib
    import pytest
    from winhands import uia
    keys = []

    @contextlib.contextmanager
    def busy(**kw):
        raise winhands.common.WindowBusy("clipboard is busy")
        yield
    monkeypatch.setattr(winhands.clipboard, "_clip_lock", busy)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: keys.append(k))
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = d._reset_wake = lambda h: None
    with pytest.raises(winhands.common.WindowBusy):
        d.paste("nueva", hwnd=9, replace=True)
    assert keys == []                                                     # nothing was deleted


def test_text_the_page_completed_is_not_old_text():
    from winhands.tree import completed
    assert completed("facebook.com", "face", "")
    assert not completed("facevieja", "face", "vieja")                    # never deleted
    assert not completed("412272", "412", "272") and not completed("4120", "412", "")
    assert not completed("fac", "face", "") and not completed("facebook.com", "face", None)


def test_paste_replace_keeps_the_field_when_another_program_holds_the_clipboard(monkeypatch):
    import contextlib
    import pytest
    from winhands import uia
    keys = []

    def refuse(*a, **kw):
        raise OSError("could not open Windows clipboard")
    monkeypatch.setattr(winhands.clipboard, "_clip_lock", lambda **kw: contextlib.nullcontext())
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda *a: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda *a, **kw: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_set_transient", refuse)
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: keys.append(k))
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = d._reset_wake = lambda h: None
    with pytest.raises(OSError):
        d.paste("nueva", hwnd=9, replace=True)
    assert keys == []


def test_parked_window_activated_after_the_user_closed_theirs_is_not_a_pick(monkeypatch):
    from winhands import uia
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    winhands.winapi._u32.IsWindow = lambda h: h != 77                                 # closed from its taskbar thumbnail
    g.check(9)
    assert summoned == [] and g.user == 0


def test_window_minimized_right_after_being_picked_stays_minimized(monkeypatch, tmp_path):
    from winhands import uia
    d, st = _far_window(monkeypatch, tmp_path)
    st["rect"], iconic = (0, 0, 1920, 1040), [0]
    winhands.winapi._u32.IsIconic = lambda h: iconic[0]
    monkeypatch.setattr(uia.time, "sleep", lambda s: iconic.__setitem__(0, 1 if s else 0))
    assert d.show_on_screen(9) is False and st["shown"] == []


def _paged_field(monkeypatch, value, on_key):
    """Desk with one Chromium field whose text is value[0]; on_key(key) plays the page."""
    from winhands import uia
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    clock = [0.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: clock.__setitem__(0, clock[0] + 0.05) or clock[0])
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, hwnd=None: on_key(k))
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._live = lambda rec: rec
    d._require_focus = lambda *a: None
    d._read_value = lambda rec: value[0][:500]
    return d


def test_clear_field_repeats_a_lost_ctrl_a_and_never_writes_over_old_text(monkeypatch):
    import pytest
    value, state = ["272"], {"sel": False, "lost": 1}

    def page(k):
        if k == "ctrl+a":
            state["lost"] -= 1
            state["sel"] = state["lost"] < 0
        elif k == "backspace":
            value[0] = "" if state["sel"] else value[0][:-1]
    d = _paged_field(monkeypatch, value, page)
    rec = {"role": "edit", "name": "Ancho"}
    d._clear_field(rec, 9)
    assert value == [""]                                                   # the first Ctrl+A was lost
    value[0], state["lost"] = "If(vieja; 1)" + "x" * 600, 99
    with pytest.raises(RuntimeError, match="was not written"):
        d._clear_field(rec, 9)
    d = _paged_field(monkeypatch, ["0,00"], lambda k: None)                 # a money mask that never empties
    d._clear_field(rec, 9)


def test_long_text_is_compared_whole_not_only_the_first_500_characters(monkeypatch):
    import pytest
    keys = []
    import contextlib
    monkeypatch.setattr(winhands.clipboard, "_clip_lock", lambda **k: contextlib.nullcontext())
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda s: None)
    d = _paged_field(monkeypatch, [""], keys.append)
    text = "Set(a; 1);\n" * 1000
    d._steady_front = lambda: True
    d._settled = lambda rec, t, before: (True, t[:500])
    below = ["Set(vieja; 2)"]
    d.copy = lambda hwnd=None, _wait=0: text + below[0]
    rec = {"role": "edit", "name": "Formula"}
    with pytest.raises(RuntimeError, match="further down"):
        d._write_checked(rec, 9, text, lambda: None)
    waits = []
    d.copy = lambda hwnd=None, _wait=0: waits.append(_wait) or (text if len(waits) > 1 else "Set(a; 1);")
    keys.clear()
    d._write_checked(rec, 9, text, lambda: None)                           # one line at first: read again, not an error
    assert len(waits) == 2 and keys == ["ctrl+end"]


def test_combo_box_focus_counts_when_its_inner_field_has_it():
    from types import SimpleNamespace
    from winhands import uia

    def el(focus, *kids):
        return SimpleNamespace(HasKeyboardFocus=focus, GetChildren=lambda: kids)
    d = object.__new__(uia.Desk)
    d._ctl = lambda rec: rec["el"]
    assert d._wait_focus({"role": "combo box", "el": el(False, el(False, el(True)))}, timeout=0.05) is True
    assert d._wait_focus({"role": "combo box", "el": el(False, el(False))}, timeout=0.05) is False


def test_paste_retry_keeps_the_field_until_the_text_is_on_the_clipboard_again(monkeypatch):
    import contextlib
    import types
    from winhands import uia
    log, offers = [], []

    def offer(*a, **kw):
        log.append("offer")
        offers.append(1)
        return types.SimpleNamespace(wait=lambda s: False) if len(offers) == 1 else None
    clock = [0.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: clock.__setitem__(0, clock[0] + 0.3) or clock[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_lock", lambda **kw: contextlib.nullcontext())
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda *a: log.append("restore"))
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", offer)
    monkeypatch.setattr(winhands.clipboard, "_clip_set_transient", lambda t: log.append("set"))
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: log.append(k))
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = d._reset_wake = lambda h: None
    d._clear_field = lambda *a, **kw: log.append("clear")
    d.paste("nueva", hwnd=9, replace=True)      # the second try, without an offer, worked: it is not a timeout
    assert log == ["offer", "clear", "ctrl+v", "offer", "set", "clear", "ctrl+v", "restore"]


def test_wait_focus_accepts_the_field_inside_a_wrapper_group():
    from types import SimpleNamespace
    from winhands import uia

    def el(focused, *children):
        return SimpleNamespace(HasKeyboardFocus=focused, GetChildren=lambda: children)
    d = object.__new__(uia.Desk)
    d._ctl = lambda rec: rec["el"]
    inner = el(False, el(False, el(True)))
    assert d._wait_focus({"role": "group", "el": inner}, timeout=0.3) is True
    assert d._wait_focus({"role": "custom", "el": inner}, timeout=0.3) is True
    assert d._wait_focus({"role": "group", "el": el(False, el(False))}, timeout=0.2) is False
    assert d._wait_focus({"role": "document", "el": inner}, timeout=0.2) is False   # any field of the page would do


def test_settled_accepts_a_forced_case_and_the_default_of_an_emptied_field(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d._ctl = lambda rec: SimpleNamespace(IsPassword=False)
    clock = [0.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: clock.__setitem__(0, clock[0] + 0.5) or clock[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def ok(got, text, before):
        d._read_value = lambda rec: got
        return d._settled({}, text, before)[0]
    assert ok("ABC", "abc", "old") is True
    assert ok("ABC", "abc", "ABC") is False                     # nothing was written: the old text is still there
    assert ok("$0.00", "", "$15.00") is True and ok("__/__/____", "", "01/02/2026") is True
    assert ok("$15.00", "", "$15.00") is False and ok("old", "", "old") is False


def test_a_dialog_parked_with_its_owner_is_not_taken_for_a_window_of_another_session(monkeypatch, tmp_path):
    from winhands import uia
    d, st = _far_window(monkeypatch, tmp_path)
    d.parked = {9: (4, 100, 100)}
    assert d.ensure_ghost(9) is False and 9 not in d.ghosts
    d.parked = {}                                                # parked by another session: it has an owner
    winhands.winapi._u32.GetAncestor = lambda h, flag: 4
    assert d.ensure_ghost(9) is False and 9 not in d.ghosts


def _win32_edit(monkeypatch, answer):
    import ctypes
    from types import SimpleNamespace
    from winhands import uia
    log = []

    def send(h, m, w, l, *a):
        if m == 0x00C2:
            log.append(ctypes.wstring_at(l))
            return answer
        return 1
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_u32", SimpleNamespace(SendMessageTimeoutW=send, IsWindow=lambda h: 1))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: log.append(("vtext", s)))
    d = object.__new__(uia.Desk)
    d._ctl = lambda rec: SimpleNamespace(NativeWindowHandle=5)
    return d, log


def test_win32_edit_keeps_line_breaks_and_a_slow_one_is_never_written_twice(monkeypatch):
    import pytest
    from winhands import uia
    d, log = _win32_edit(monkeypatch, 1)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Edit")
    d._set_text({}, "a\nb\r\nc")
    assert log == ["a\r\nb\r\nc"]                               # a classic Edit joins lines split by a lone \n
    d, log = _win32_edit(monkeypatch, 0)                         # did not answer in time: it may still apply it
    with pytest.raises(uia.inputs.InputNotDelivered):
        d._set_text({}, "invoice")
    assert log == ["invoice"]


def test_paste_without_replace_never_sends_ctrl_v_twice(monkeypatch):
    import pytest
    from types import SimpleNamespace
    from winhands import uia
    d, log = _paste_desk(monkeypatch, lambda log: SimpleNamespace(wait=lambda s: False))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    clock = [0.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: clock.__setitem__(0, clock[0] + 0.3) or clock[0])
    with pytest.raises(RuntimeError, match="paste timed out"):
        d.paste("formula", hwnd=9)
    assert log.count(("key", "ctrl+v")) == 1


def test_a_code_editor_view_with_an_ellipsis_is_part_of_the_text():
    from winhands.tree import field_holds, shows_part_of
    lines = [f"Set(var{i}; {i});" for i in range(200)]
    full = "\n".join(lines)
    view = "\n".join(lines[:10]) + "\u2026" + "\n".join(lines[-10:])         # Monaco with everything selected
    assert shows_part_of(view, full) and shows_part_of(view[:450], full) and field_holds(view[:450], full)
    assert not shows_part_of(view, lines[0])                              # only one line was copied: still an error
    assert not shows_part_of("vieja\u2026" + lines[-1], full)
    assert not shows_part_of(lines[5] + "\u2026" + lines[2], full)         # out of order
    assert shows_part_of('Text: "a\u2026b"', 'Text: "a\u2026b"; Otro: 1')     # an ellipsis of the formula itself


def _long_editor(monkeypatch, copied, shown):
    """A focused code editor: Ctrl+C puts `copied` in the clipboard (None: the page does not answer) and its
    accessible value is `shown`."""
    from types import SimpleNamespace
    from winhands import uia
    clip = ["user_clip"]
    now = [0.0]
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.clipboard, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(winhands.clipboard, "_clip_set", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: None)
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: clip.__setitem__(0, copied)
                        if spec == "ctrl+c" and copied is not None else None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    rec = {"hwnd": 9, "role": "edit", "name": "Power Fx", "value": shown, "rect": (467, 260, 1798, 400)}
    d._id = lambda i, name, role: 72
    d._checked = lambda i: (rec, {"role": "edit", "name": "Power Fx", "rect": rec["rect"]})
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=True, GetValuePattern=lambda: SimpleNamespace(Value=shown))
    return d, clip


def _formula():
    full = "\n".join(f"Set(var{i}; 'ID PMO' + {i * 7});;" for i in range(1200))
    return full, full[:479] + "\u2026" + full[-344:]    # as measured in Power Apps Studio with everything selected


def test_copy_of_a_long_formula_must_reach_the_end_the_editor_shows(monkeypatch):
    import pytest
    full, view = _formula()
    d, clip = _long_editor(monkeypatch, full.replace("\n", "\r\n"), view)
    assert d.copy(72) == full.replace("\n", "\r\n") and clip[0] == "user_clip"
    d, clip = _long_editor(monkeypatch, full[:20000], view)               # the beginning is right, the end is missing
    with pytest.raises(RuntimeError, match="copy read text that is not in"):
        d.copy(72)
    assert clip[0] == "user_clip"


def test_copy_never_returns_the_visible_lines_as_the_whole_text(monkeypatch):
    import pytest
    full, _ = _formula()
    for shown in (full[-344:], full[:100] + "\u2026" + full[-100:]):       # both under the 500-character limit
        d, clip = _long_editor(monkeypatch, None, shown)
        with pytest.raises(RuntimeError, match="copy got no answer"):
            d.copy(72)
        assert clip[0] == "user_clip"
    assert _long_editor(monkeypatch, None, "RGBA(0;0;0;0)")[0].copy(72) == "RGBA(0;0;0;0)"
    assert _long_editor(monkeypatch, None, "")[0].copy(72) == ""


# --- popups of a browser winhands works on (bubbles like "Restore pages?", menus) never show over the user's screen ---

def _popup_desk(monkeypatch, fg=77):
    """Browser 1 (parked at -16000) with popup 2, which Chromium put on the monitor. 77: the user's window."""
    import threading
    from types import SimpleNamespace
    from winhands import uia
    rects = {1: (-16000, 0, -14080, 1000), 2: (300, 60, 717, 256), 77: (0, 0, 1920, 1000)}
    owner, log = {2: 1}, []

    def rect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    def move(h, after, x, y, w, hp, flags):
        log.append((h, after, flags))
        if not flags & 2:
            x0, y0, x1, y1 = rects[h]
            rects[h] = (x, y, x + x1 - x0, y + y1 - y0)
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: owner.get(h, h) if f == 3 else 0 if f == 1 else h, GetDesktopWindow=lambda: 0,
        IsWindow=lambda h: 1, IsIconic=lambda h: 0, IsWindowVisible=lambda h: 1, IsWindowEnabled=lambda h: 1,
        GetWindowRect=rect, SetWindowPos=move, GetForegroundWindow=lambda: fg, GetWindowLongW=lambda h, i: 0))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Notepad" if h == 77 else "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_screen_area", lambda r: (0, 0, 1920, 1040))
    monkeypatch.setattr(winhands.winapi, "_owned", lambda h: [2] if h == 1 else [])
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 500)
    d = object.__new__(uia.Desk)
    d.ghosts, d._awake_bg, d.parked, d._park_lock = {1: object()}, set(), {}, threading.Lock()
    return d, rects, log


def test_browser_bubble_goes_off_screen_with_its_parked_window_and_comes_back(monkeypatch):
    d, rects, log = _popup_desk(monkeypatch)
    d._fade_new(2)                                                       # created: moved before it shows
    assert rects[2] == (-15700, 60, -15283, 256)
    assert log[0][2] & 0x4400 == 0x0400                                  # never waits for the busy browser
    d._park_dialog(2)
    assert len(log) == 1                                                 # shown there: nothing left to do
    rects[2] = (300, 60, 717, 256)                                       # Chromium lays it out again
    d._popup_moved(2)
    assert rects[2][0] == -15700
    d._unpark(1)                                                         # the user picked the window
    assert rects[2] == (300, 60, 717, 256) and d.parked == {}
    d.ghosts.clear()
    d._popup_moved(2)
    d._park_dialog(2)
    assert rects[2] == (300, 60, 717, 256)                               # their window, their bubble


def test_bubble_that_was_already_showing_is_parked_with_its_window(monkeypatch):
    from types import SimpleNamespace
    d, rects, log = _popup_desk(monkeypatch)
    watched = []
    d.parker = SimpleNamespace(watch=watched.append)
    d.last_ghost_use = 0
    assert d.ensure_ghost(1) is True
    assert rects[2][0] == -15700 and watched == [500]


def test_bubble_as_target_parks_its_window_and_never_itself(monkeypatch):
    d, rects, log = _popup_desk(monkeypatch)
    d.last_ghost_use = 0
    assert d.ensure_ghost(2) is True and list(d.ghosts) == [1]           # was parked alone, and came back on screen
    assert d._is_ghost(2) and d._is_ghost(1) and not d._is_ghost(77)


def test_app_that_keeps_moving_its_bubble_is_not_fought_forever(monkeypatch):
    d, rects, log = _popup_desk(monkeypatch)
    for _ in range(40):
        rects[2] = (300, 60, 717, 256)
        d._popup_moved(2)
    assert len(log) == 12


def test_bubble_of_a_browser_behind_the_users_window_stays_behind_it(monkeypatch):
    d, rects, log = _popup_desk(monkeypatch)
    d.ghosts, d._awake_bg = {}, {1}
    rects[1] = (100, 0, 1500, 900)
    d._park_dialog(2)
    assert rects[2] == (300, 60, 717, 256) and [x[:2] for x in log] == [(2, 77)]
    log.clear()
    rects[77] = (-1920, 0, 0, 1000)                                      # nothing of the user's under it
    d._park_dialog(2)
    assert log == []


def test_click_on_a_bubble_goes_to_the_bubble_not_to_the_page_under_it(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    d, rects, log = _popup_desk(monkeypatch)
    sent = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, b, c, hwnd: sent.append(hwnd))
    monkeypatch.setattr(winhands.desk_tree, "stale_reason", lambda *a, **k: None)
    monkeypatch.setattr(winhands.desk_mouse, "stale_reason", lambda *a, **k: None)
    rec = {"hwnd": 1, "popup": 2, "role": "button", "name": "Restaurar", "rect": (0, 0, 50, 20)}
    d.stop, d.confirmed, d._reset_wake = (lambda: None), False, lambda h: None
    d._id, d._checked = (lambda i, a, b: i), (lambda i: (rec, rec))
    d._scroll_if_clipped = lambda r, lv, cy: lv
    d.click(5)
    rec.pop("popup")
    d.click(5)
    assert sent == [2, 1]


# --- picking a parked window from the taskbar works the first time ---

def _clicked_taskbar(g):
    from winhands import uia
    g._note_click(uia.time.monotonic())                                  # the loop saw the button down on it


def test_pick_counts_when_windows_activates_the_bubble_of_the_window(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    g.check(10)                                                          # 9's bubble came up by itself: not a pick
    assert summoned == [] and gave == [77]
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    _clicked_taskbar(g)
    g.check(10)
    assert summoned == [9] and gave == [] and g.user == 9


def test_pick_from_a_thumbnail_counts_once_it_is_gone(monkeypatch):
    from winhands import uia
    for idle in (0.05, 1.2):                                             # also when a loaded PC reports it late
        g, gave, summoned = _pick_guard(monkeypatch, idle=idle)
        _clicked_taskbar(g)
        winhands.winapi._u32.WindowFromPoint = lambda p: 77                          # the cursor is over the user's window now
        g.check(9)
        assert summoned == [9] and gave == []


def test_a_click_that_opened_another_window_does_not_pick_the_parked_one(monkeypatch):
    from winhands import uia
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    _clicked_taskbar(g)
    winhands.winapi._u32.WindowFromPoint = lambda p: 77
    g.check(78)                                                          # the click was for this window of theirs
    g.check(9)                                                           # then the parked one activated itself
    assert summoned == [] and gave == [78]


def test_taskbar_click_shows_the_window_when_its_bubble_had_the_foreground(monkeypatch):
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    minimized = []
    g.on_minimize = minimized.append
    g.prev = 10                                                          # bubble of 9, off-screen
    g._min_event(0, 0x16, 9, 0, 0, 0, 0)
    assert summoned == [9] and minimized == []


def test_other_sessions_do_not_take_back_a_window_the_user_just_picked(monkeypatch):
    from winhands import uia
    told = set()
    monkeypatch.setattr(winhands.focus, "_tell_picked", told.add)
    monkeypatch.setattr(winhands.focus, "_told_picked", lambda h, secs=5.0: h in told)
    g, gave, summoned = _pick_guard(monkeypatch, idle=0.05)
    g.check(9)
    assert told == {9}
    g, gave = _guard(monkeypatch, idle=3.0)                              # another session of the same browser
    g.desk.ghosts = {}
    g.check(9)
    assert gave == [] and g.user == 9
    told.clear()
    g, gave = _guard(monkeypatch, idle=3.0)
    g.check(9)
    assert gave == [77]                                                  # nobody picked it: self-activation


def test_the_picked_mark_ends_when_the_user_leaves_that_window(monkeypatch):
    from winhands import uia
    told, idle = {9}, [0.05]
    monkeypatch.setattr(winhands.focus, "_told_picked", lambda h, secs=5.0: h in told)
    monkeypatch.setattr(winhands.focus, "_forget_picked", told.discard)
    g, gave = _guard(monkeypatch, idle=3.0)
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: idle[0])
    g.prev = 9
    g.check(77)                                                          # back to their editor
    assert not told
    idle[0] = 3.0
    g.check(9)
    assert gave == [77] and g.user == 77                                 # it came up by itself: not their choice


def test_picked_mark_is_read_by_other_sessions_and_expires(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    props, now = {}, [1000.0]
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(SetPropW=lambda h, n, v: props.__setitem__(h, v),
                                                    GetPropW=lambda h, n: props.get(h)))
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    assert not winhands.focus._told_picked(9)
    winhands.focus._tell_picked(9)
    assert winhands.focus._told_picked(9) and not winhands.focus._told_picked(8)
    now[0] += 6
    assert not winhands.focus._told_picked(9)


def test_between_tasks_a_parked_window_never_keeps_the_foreground(monkeypatch):
    from winhands import uia
    g, gave, summoned = _pick_guard(monkeypatch, idle=5.0)
    monkeypatch.setattr(winhands.parking, "_parked_far", lambda h: h == 9)
    g.until = 0.0                                                        # the guard rests, 9 is still parked
    g.check(78)                                                          # the user moved to another window
    g.check(9)                                                           # Chromium activated itself, off-screen
    assert gave == [78] and summoned == []
    g.desk.ghosts.clear()
    g.prev = 0
    g.check(9)
    assert gave == [78]                                                  # nothing parked: not our business


# --- windows Chromium opened almost off-screen, next to a parked one ---

SLIVER = (-3804, 13, -1882, 1034)                                        # seen live: 38 px at the side of a monitor


def _stray_guard(monkeypatch, rect=SLIVER, idle=0.05, switcher=True):
    """Two monitors, browser window 5 at `rect` with bubble 6; nobody parked it."""
    from types import SimpleNamespace
    from winhands import uia
    rects, state = {5: rect, 6: (-1900, 50, -1500, 200)}, {"fg": 5, "iconic": set(), "idle": idle}

    def get_rect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: 5 if f == 3 and h == 6 else h, GetWindowRect=get_rect, IsWindow=lambda h: 1,
        IsWindowVisible=lambda h: 1, IsIconic=lambda h: h in state["iconic"],
        GetForegroundWindow=lambda: state["fg"]))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 500)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(winhands.winapi, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(winhands.winapi, "_screen_area", lambda r: (-1920, 0, 0, 1032) if r[0] < 0 else (0, 0, 1920, 1032))
    monkeypatch.setattr(winhands.focus, "_tell_picked", lambda h: None)
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: state["idle"])
    monkeypatch.setattr(uia.inputs, "consent", False)
    g = winhands.focus.FocusGuard(None)
    monkeypatch.setattr(winhands.winapi, "_mouse_on", lambda h: state.get("mouse", False), raising=False)
    monkeypatch.setattr(g, "_picked", lambda prev: switcher)
    monkeypatch.setattr(g, "_kbd_switched", lambda: False)
    shown = []
    g.on_stray = shown.append
    return g, shown, state, rects


def test_a_sliver_the_user_clicks_or_drags_stays_where_they_left_it(monkeypatch):
    from winhands import uia
    g, shown, state, _ = _stray_guard(monkeypatch, switcher=False)
    state["mouse"] = True
    g._note_stray(5)
    assert g._stray is None
    state["mouse"] = False
    g._note_stray(5)
    state["mouse"] = True                                                # they took it before the wait was over
    g._check_stray(uia.time.monotonic() + 0.5)
    assert shown == [] and g._stray is None


def test_minimize_puts_away_a_window_shared_by_a_session_that_found_it_open(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    d, wp = object.__new__(uia.Desk), winhands.winapi._WP(showCmd=3)
    d._ghost_lock, d.ghosts = uia.threading.RLock(), {9: wp}
    d.resolve = lambda t=None: SimpleNamespace(NativeWindowHandle=9, Name="w")
    monkeypatch.setattr(uia.inputs, "virtual", False)
    d.minimize(9)
    assert d.ghosts[9].showCmd == 2 and d.ghosts[9].flags & 2            # it was maximized: so when it is opened


def test_picking_a_window_that_shows_only_a_sliver_brings_it_on_screen(monkeypatch):
    from winhands import uia
    for h in (5, 6):                                                     # Windows may activate its bubble instead
        g, shown, state, _ = _stray_guard(monkeypatch)
        state["fg"] = h
        g._event(0, 3, h, 0, 0, 0, 0)                                    # no task running, nothing parked
        g._check_stray(uia.time.monotonic() + 0.2)
        assert shown == [5] and g._stray is None


def test_picking_a_minimized_sliver_waits_for_the_restore(monkeypatch):
    from winhands import uia
    g, shown, state, _ = _stray_guard(monkeypatch)
    state["iconic"] = {5}
    g._event(0, 3, 5, 0, 0, 0, 0)
    now = uia.time.monotonic()
    g._check_stray(now + 0.2)
    assert shown == [] and g._stray
    state["iconic"] = set()
    g._check_stray(now + 0.3)
    assert shown == [5]


def test_a_sliver_an_agent_opened_is_not_put_over_the_users_screen(monkeypatch):
    from winhands import uia
    g, shown, state, _ = _stray_guard(monkeypatch, switcher=False)       # the user is typing somewhere else
    g._event(0, 3, 5, 0, 0, 0, 0)
    now = uia.time.monotonic()
    g._check_stray(now + 0.2)
    assert shown == [] and g._stray                                      # time for its session to give the screen back
    state["fg"] = 77
    g._check_stray(now + 0.4)
    assert shown == [] and g._stray is None
    state["idle"] = 9.0                                                  # nobody at the PC: nobody picked it
    g._event(0, 3, 5, 0, 0, 0, 0)
    assert g._stray is None


def test_only_a_sliver_of_a_browser_counts_as_out_of_view(monkeypatch):
    from winhands import uia
    for rect, stray in ((SLIVER, True), ((-3779, 38, -1852, 1063), True), ((1880, 0, 3800, 1000), True),
                        ((-16000, 0, -14080, 1000), False), ((1919, 0, 3839, 1000), False),
                        ((-2600, 0, -900, 1000), False), ((-1929, -9, 9, 1029), False), ((75, 25, 1825, 1000), False)):
        g, shown, state, _ = _stray_guard(monkeypatch, rect=rect)
        assert winhands.parking._is_stray(5) is stray, rect
    g, shown, state, _ = _stray_guard(monkeypatch)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "spotify.exe")
    g._event(0, 3, 5, 0, 0, 0, 0)
    assert g._stray is None


def test_browser_bubble_is_listed_with_its_window_not_as_one_more(monkeypatch):
    from winhands import uia
    d, rects, log = _popup_desk(monkeypatch)
    titles = {1: "Power Apps - Brave", 2: "Restore pages?", 77: "Notes"}
    winhands.winapi._u32.IsZoomed = lambda h: 0
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [2, 1, 77])
    monkeypatch.setattr(winhands.winapi, "_title", titles.get)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(d, "check_ghosts", lambda: None)
    monkeypatch.setattr(d, "_other_session", lambda h: None)
    d.ghosts, d.hidden = {}, set()
    lines = d.windows().splitlines()
    assert [x.split()[0] for x in lines] == ["hwnd=1", "hwnd=77"]
    assert lines[0].endswith('popup: hwnd=2 "Restore pages?"') and "popup" not in lines[1]
    d.hidden = {1}                                                       # its window is not listed: keep the bubble
    assert [x.split()[0] for x in d.windows().splitlines()] == ["hwnd=2", "hwnd=77"]


def test_focus_guard_tries_again_after_it_gave_up(monkeypatch):
    from winhands import uia
    g, gave = _guard(monkeypatch)
    for _ in range(8):
        g.check(9)
    now = uia.time.monotonic()
    assert len(gave) == 6 and now < g._retry_t < now + 1                 # the window kept the front for 6 s before
    g.gave = []
    g.check(9)
    assert len(gave) == 7 and g._retry_t == 0.0


def test_a_window_shared_by_two_sessions_goes_back_open_when_the_last_one_leaves(monkeypatch, tmp_path):
    from winhands import uia
    for cmd, back in ((1, 4), (3, 4), (2, 7)):          # open, maximized: shown behind; minimized: minimized again
        d, st = _far_window(monkeypatch, tmp_path)
        st["fg"] = 5
        d._other_session = lambda h: False
        d.ghosts = {9: winhands.winapi._WP(uia.ctypes.sizeof(winhands.winapi._WP), 0, cmd, rcNorm=uia.ctypes.wintypes.RECT(0, 0, 900, 700))}
        monkeypatch.setattr(winhands.winapi, "_slot_behind", lambda *a: None)
        d.unghost(9, minimize=True)
        assert st["shown"][-1] == back


def test_paste_offer_tells_the_users_copy_from_its_own():
    """Real clipboard: the offer, a text set for the page and an empty clipboard are ours; anything newer is theirs."""
    from winhands import uia
    foreign = winhands.clipboard._clip_foreign
    with winhands.clipboard._clip_lock():
        orig = winhands.clipboard._clip_save()
        try:
            winhands.clipboard._clip_offer("formula")
            assert foreign({"formula"}) is False
            winhands.clipboard._clip_set_transient("formula")
            assert foreign({"formula"}) is False
            winhands.clipboard._clip_set("algo mío")
            assert foreign({"formula"}) is True
            winhands.clipboard._clip_give_back([], {"formula"})
            assert winhands.clipboard._clip_get() == "algo mío"
            assert winhands.clipboard._open_clip()
            winhands.winapi._mu.EmptyClipboard(), winhands.winapi._mu.CloseClipboard()
            assert foreign({"formula"}) is False
            assert winhands.clipboard._open_clip()
            winhands.winapi._mu.EmptyClipboard(), winhands.clipboard._clip_put_bytes(8, b"\0" * 64), winhands.winapi._mu.CloseClipboard()
            assert foreign({"formula"}) is True             # a screenshot
        finally:
            winhands.clipboard._clip_restore(orig)


def test_a_popup_of_a_window_marked_as_a_child_still_belongs_to_it():
    """Real windows. While its owner is marked (inputs._as_child) Windows says the desktop owns the popup."""
    import contextlib
    import ctypes
    from winhands import inputs, uia, watchdog
    u = ctypes.WinDLL("user32")
    u.CreateWindowExW.restype = ctypes.c_void_p
    u.CreateWindowExW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32] + [ctypes.c_int] * 4 \
        + [ctypes.c_void_p] * 4
    u.DestroyWindow.argtypes = [ctypes.c_void_p]
    new = lambda owner: u.CreateWindowExW(0, "STATIC", "winhands test", 0x80000000 if owner else 0x00CF0000,
                                         0, 0, 9, 9, owner, None, None, None)
    main = new(None)
    popup = new(main)
    nested = new(popup)
    try:
        for marked in (False, True):
            with inputs._as_child(main) if marked else contextlib.nullcontext():
                assert (winhands.winapi._u32.GetAncestor(popup, 3) == main) is not marked  # what Windows says
                assert [winhands.winapi._root_owner(h) for h in (main, popup, nested)] == [main] * 3, marked
                assert {popup, nested} <= set(winhands.winapi._owned(main))  # and one of the input method
                assert watchdog.root_owner(watchdog._user32(), popup) == main
    finally:
        u.DestroyWindow(main)


def test_diff_shows_the_new_page_when_a_big_one_goes_away():
    before = {i: f'{i} text "old {i}"' for i in range(100)}
    after = {i: f'{i} text "new {i}"' for i in range(200, 230)}
    out = diff(before, after).splitlines()
    assert out[:30] == [f'+ {line}' for line in after.values()]     # nothing new is hidden by what went away
    gone = [line for line in out if line.startswith("- ")]
    assert gone[0] == '- 0 text "old 0"' and len(gone) == 9
    assert gone[-1] == "- ... and 92 more gone"


def test_diff_lists_every_removed_line_when_they_are_few():
    before = {i: f'{i} button "B{i}"' for i in range(12)}
    assert diff(before, {}).splitlines() == [f"- {line}" for line in before.values()]


def test_diff_cap_counts_the_new_lines_it_leaves_out():
    after = {i: f'{i} text "t{i}"' for i in range(100)}
    out = diff({500: '500 button "Close"'}, after, cap=80).splitlines()
    assert len(out) == 82
    assert out[80] == "... +20 more changes" and out[81] == '- 500 button "Close"'


def test_diff_lists_every_removed_line_while_there_is_room():
    before = {i: f'{i} text "row {i}"' for i in range(30)}
    out = diff(before, {50: '50 text "Deleted"'}).splitlines()
    assert out == ['+ 50 text "Deleted"'] + [f"- {line}" for line in before.values()]


def _scroll_desk(monkeypatch, sp=None, sip=None, el=None):
    """A desk over a covered browser with one list, and a clock that only moves when the code sleeps."""
    from types import SimpleNamespace
    from winhands import uia
    now = [0.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi._u32, "GetForegroundWindow", lambda: 999)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    rec = {"hwnd": 9, "role": "list", "name": "Rows", "rect": (0, 0, 300, 400), "scrollable": sp is not None, "el": el}
    d = object.__new__(uia.Desk)
    d.flat = {9: []}
    d._id = lambda i, name, role: 1
    d._checked = lambda i: (rec, {"rect": rec["rect"]})
    d._live = lambda r: {"rect": r["rect"]}
    d._reset_wake = lambda h=None: None
    d._ctl = lambda r: SimpleNamespace(GetScrollPattern=lambda: sp, GetScrollItemPattern=lambda: sip)
    return d, now


class _Glide:
    """A container that moves 20 % in each scroll, along 0.12 s."""
    VerticallyScrollable = True

    def __init__(self, at=0.0):
        self.now, self.at, self.goal, self.t, self.cut = None, at, at, 0.0, 0

    @property
    def VerticalScrollPercent(self):
        return self.goal if self.now[0] - self.t >= 0.12 else self.at + (self.goal - self.at) * (self.now[0] - self.t) / 0.12

    def Scroll(self, h, v, waitTime):
        assert waitTime == 0
        self.cut += self.VerticalScrollPercent != self.goal  # sent while the last one was still gliding
        self.at = self.VerticalScrollPercent
        self.goal, self.t = min(100.0, self.at + 20), self.now[0]


def test_scroll_waits_for_each_glide_and_no_longer(monkeypatch):
    sp = _Glide()
    d, now = _scroll_desk(monkeypatch, sp=sp)
    sp.now = now
    d.scroll(1, "down", n=9)
    assert sp.VerticalScrollPercent == 60 and sp.cut == 0
    assert now[0] < 1.2                                    # three fixed waits took 1.5 s


def test_scroll_at_the_end_waits_no_more_than_before(monkeypatch):
    sp = _Glide(at=100.0)
    d, now = _scroll_desk(monkeypatch, sp=sp)
    sp.now = now
    d.scroll(1, "down", n=3)
    assert now[0] < 0.56


def test_action_scroll_into_view_ends_when_the_element_stops(monkeypatch):
    from types import SimpleNamespace
    top = [900]

    class El:
        @property
        def CurrentBoundingRectangle(self):
            return SimpleNamespace(left=0, top=top[0], right=9, bottom=top[0] + 20)
    sip = SimpleNamespace(ScrollIntoView=lambda waitTime: top.__setitem__(0, 100) or True)
    d, now = _scroll_desk(monkeypatch, sip=sip, el=El())
    assert d.action(1, "scroll_into_view") is True
    assert top == [100] and 0.2 <= now[0] < 0.35

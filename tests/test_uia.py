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
    monkeypatch.setattr(uia, "_exe", lambda pid: "ShellExperienceHost.exe")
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
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [42])
    monkeypatch.setattr(uia, "_title", lambda h: "Minecraft")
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
        d._wins = lambda: {9: Win()} if calls else (calls.append(1) or {})
        d._usable, d._guard, d.stop, d._spawn, d._front = (lambda w: True), (lambda w: None), (lambda: None), \
            (lambda cmd, show=None: None), front
        d.win, d.hidden = None, set()
        return d
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [])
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
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [2, 1])
    monkeypatch.setattr(uia, "_title", lambda h: titles.get(h, ""))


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
    monkeypatch.setattr(uia, "_modal", lambda h: h == 2)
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
    monkeypatch.setattr(uia, "_u32", _U32())
    monkeypatch.setattr(uia, "_modal", lambda h: h == 2)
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
    monkeypatch.setattr(uia, "_u32", _U32(fg=1, owner_enabled=True))
    monkeypatch.setattr(uia, "_modal", lambda h: False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    assert d.after_action() == "mode=diff" and d.win is owner


def test_resolve_redirects_a_blocked_target_to_its_modal_dialog(monkeypatch):
    from winhands import uia
    owner, picker = _Win(1, "Chrome"), _Win(2, "Abrir", "#32770")
    d = object.__new__(uia.Desk)
    d.win, d.deny, d.ghosts = owner, [], {}
    d._alive = lambda w: True
    d.auto = type("A", (), {"ControlFromHandle": lambda s, h: {1: owner, 2: picker}[h]})()
    monkeypatch.setattr(uia, "_dialog_of", lambda h: 2 if h == 1 else None)
    monkeypatch.setattr(uia, "_u32", _U32())
    assert d.resolve() is picker                       # the picker opened late: still found
    assert d.resolve(1) is picker                      # an explicit owner target is blocked too
    monkeypatch.setattr(uia, "_u32", _U32(owner_enabled=True))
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
    monkeypatch.setattr(uia, "_dialog_of", lambda h: 2 if h == 1 and parked else None)
    monkeypatch.setattr(uia, "_u32", _U32())
    assert d.resolve() is picker and parked[0] == 1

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
    monkeypatch.setattr(uia, "_mu", fake)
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
    with pytest.raises(uia.GuardBlocked):
        d.menu("Archivo", "Eliminar")
    d.confirmed = True
    d.menu("Archivo", "Eliminar")
    assert posted == [(77, 0x0111, 103, 0)]


def test_ghost_book_mirrors_parked_windows_to_a_file(monkeypatch, tmp_path):
    from winhands import uia
    monkeypatch.setattr(uia, "_GHOST_DIR", tmp_path)
    book = uia.GhostBook()
    wp = uia._WP(uia.ctypes.sizeof(uia._WP), 2, 2)
    wp.rcNorm.left, wp.rcNorm.top, wp.rcNorm.right, wp.rcNorm.bottom = 10, 20, 810, 620
    book[5] = wp
    saved = uia.json.loads(uia._ghost_file().read_text(encoding="utf-8"))
    assert saved == {"5": [2, 2, 0, 0, 0, 0, 10, 20, 810, 620]}
    book.pop(5, None)
    assert not uia._ghost_file().exists()


def test_recover_ghosts_puts_back_windows_left_by_a_dead_winhands(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(uia, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(uia, "_alive_pid", lambda pid: pid == 222)
    left = {5: -16000, 6: 100, 7: -16000}  # 6 was already moved back by the user; 7 belongs to a live winhands
    placed = []

    def rect(h, r):
        r._obj.left = left[h]
        return 1
    moved = []
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(IsWindow=lambda h: 1, GetWindowRect=rect,
                                                       ShowWindow=lambda h, c: 1,
                                                       SetWindowPlacement=lambda h, wp: placed.append(h) or 1,
                                                       SetWindowPos=lambda h, *a: moved.append((h, a[1], a[2])) or 1))
    monkeypatch.setattr(uia, "_owned_offscreen", lambda h: [9] if h == 5 else [])  # its parked "Guardar como"
    restored = []
    monkeypatch.setattr(uia, "_owned", lambda h: [9] if h == 5 else [])
    monkeypatch.setattr(uia, "_restore_alpha", restored.append)          # left transparent: visible again
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    row = [0, 2, 0, 0, 0, 0, 10, 20, 810, 620]
    (tmp_path / "ghosts-111.json").write_text(uia.json.dumps({"5": row, "6": row}), encoding="utf-8")
    (tmp_path / "ghosts-222.json").write_text(uia.json.dumps({"7": row}), encoding="utf-8")
    assert uia.recover_ghosts() == 1
    assert placed == [5]
    assert moved == [(9, 70, 80)]  # the dialog goes back on screen, near where its owner returns
    assert restored == [9]
    assert not (tmp_path / "ghosts-111.json").exists() and (tmp_path / "ghosts-222.json").exists()


def test_window_entry_picks_the_original_browser_window():
    from winhands.uia import window_entry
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
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: 1, IsWindowEnabled=lambda h: owner_enabled, GetWindowRect=rect, IsWindow=lambda h: 1,
        SetWindowPos=lambda h, after, x, y, *a: moves.append((h, x, y)) or 1))
    monkeypatch.setattr(uia, "_class_name", lambda h: cls)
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
    d, moves = _parking_desk(monkeypatch, owner_enabled=True, cls="Chrome_WidgetWin_2")
    d._park_dialog(2)                      # a menu / tooltip of the parked window: left alone
    d.ghosts = {}
    d._park_dialog(3)                      # owner not parked: left alone
    assert moves == []


def test_browser_action_maps_only_the_browsers_own_shortcuts():
    from winhands.uia import browser_action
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_exe", lambda pid: exe)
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
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 99, GetAncestor=lambda h, f: h,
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
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [])
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "consent", False)
    monkeypatch.setattr(uia, "_user_window", lambda h: h == 77)       # the user's game
    monkeypatch.setattr(uia, "_give_foreground", lambda h: (given.append(h), fg.__setitem__(0, h)))
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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
    monkeypatch.setattr(uia.inputs, "_u32", SimpleNamespace(SendMessageTimeoutW=lambda h, m, w, l, *a: calls.append(("msg", h, m, l))))
    monkeypatch.setattr(uia.inputs, "vtext", lambda s, hwnd=None: calls.append(("vtext", s, hwnd)))
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: fg[0]))
    monkeypatch.setattr(uia, "_user_window", lambda h: h == 77)
    monkeypatch.setattr(uia, "_give_foreground", lambda h: (calls.append(("give", h)), fg.__setitem__(0, h)))
    monkeypatch.setattr(uia, "_class_name", lambda h: "Edit")                 # classic Win32 edit (Notepad)
    d._set_text({}, "hola")
    assert calls == [("msg", 5, 0x00B1, -1), ("vtext", "hola", 5)] and fg == [77]
    calls.clear()
    monkeypatch.setattr(uia, "_class_name", lambda h: "HwndWrapper")          # WPF/UWP field: UIA, then give back
    d._set_text({}, "chao")
    assert calls == [("SetValue", "chao"), ("give", 77)] and fg == [77]


def _guard(monkeypatch, fg_user=77, driven_pid=500, idle=5.0, under_cursor=0, consent=False):
    from types import SimpleNamespace
    from winhands import uia
    gave = []
    pids = {77: 100, 78: 300, 9: 500, 10: 500, 11: 500}    # 77 user's game, 78 another app, 9/10/11 driven (Notepad)
    monkeypatch.setattr(uia, "_pid_of", lambda h: pids.get(h, 0))
    monkeypatch.setattr(uia, "_user_window", lambda h: h in (77, 78, 9, 10))
    monkeypatch.setattr(uia, "_give_foreground", lambda h: gave.append(h) or True)
    monkeypatch.setattr(uia, "_class_name", lambda h: "Shell_TrayWnd" if h == 1 else "X")
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: idle)
    monkeypatch.setattr(uia.inputs, "consent", consent)

    def cursor_root(p):
        return under_cursor
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: (h if f == 2 else {10: 9}.get(h, h)), IsWindow=lambda h: 1,
        GetCursorPos=lambda p: 1, WindowFromPoint=cursor_root, SetForegroundWindow=lambda h: 0))
    d = SimpleNamespace(ghosts={9: object()}, detached={}, win=None)
    g = uia.FocusGuard(d)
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
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: {3: 5, 1: 1}[f], GetDesktopWindow=lambda: 1, IsWindow=lambda h: 1,
        GetWindowLongW=lambda h, i: ex[h], SetWindowLongW=lambda h, i, v: ex.__setitem__(h, v),
        SetLayeredWindowAttributes=lambda h, k, a, f: calls.append(("alpha", a)),
        RedrawWindow=lambda *a: calls.append("redraw")))
    monkeypatch.setattr(uia, "_class_name", lambda h: "#32770")         # a Win32 dialog (Guardar como)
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
    monkeypatch.setattr(uia, "_fast_gil", lambda on: None)
    g._driven = lambda: {9}
    fg = [9]
    uia._u32.GetForegroundWindow = lambda: fg[0]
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
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetAncestor=lambda h, f: {3: 5, 1: 1}[f], GetDesktopWindow=lambda: 1))
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")  # Chromium's autofill list
    monkeypatch.setattr(uia, "_fade", lambda h: calls.append(h) or True)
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

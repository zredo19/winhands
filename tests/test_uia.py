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


def test_prune_drops_duplicate_text_child_and_trim_browser_chrome():
    from winhands.uia import trim_browser_chrome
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
    uia._u32.GetForegroundWindow = lambda: 77
    uia._u32.IsIconic = lambda h: False
    assert 9 in g._driven()
    # 2. User minimizes their game (IsIconic(77) == True) -> Brave underneath becomes theirs to watch
    uia._u32.IsIconic = lambda h: h == 77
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
    monkeypatch.setattr(uia, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(uia, "_clip_set", lambda s: clip.__setitem__(0, s))
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_title", lambda h: "Power Apps - Brave")
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_ghost_edge", lambda w, hp, skip_hwnd=0: (-3840 + 1, 0))
    monkeypatch.setattr(uia, "_rect_covered", lambda box, target_hwnd=0: False)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    # Window 88 (other monitor) does not overlap 9; window 50 (Monitor 1) overlaps 9 -> pulse slots back behind 50!
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [88, 50, 9])

    def fake_rect(h, r):
        box = {88: (-1920, 0, 0, 1020), 50: (0, 0, 1920, 1020), 9: (0, 0, 1920, 1020)}[h]
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = box
        return 1

    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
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
    d._chat_guard = lambda w, real=False: None
    d.paste = lambda text, hwnd=None: pasted.append((text, hwnd))
    d.type("https://make.powerapps.com", id=11, enter=True)
    assert sent == [("click", 9), ("key", "ctrl+a", 9), ("key", "enter", 9)]
    assert pasted == [("https://make.powerapps.com", 9)]


def test_focus_guard_give_back_slots_jumped_dialog_behind_users_window(monkeypatch):
    slotted = []
    g, gave = _guard(monkeypatch, fg_user=77)
    from winhands import uia
    uia._u32.IsIconic = lambda h: False
    uia._u32.SetWindowPos = lambda h, after, *a: slotted.append((h, after)) or 1
    g.check(10)                                            # modal dialog (#32770) owned by driven window 9
    assert gave == [77] and slotted == [(10, 77)]          # foreground back + dialog pushed behind 77


def test_background_chromium_scroll_falls_back_from_dropped_wm_mousewheel(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    sent = []
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77))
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
        VerticallyScrollable=True, Scroll=lambda h_amt, v_amt: scrolled.append((h_amt, v_amt))))
    sent.clear()
    d.scroll(1, dir="down", n=3)
    assert scrolled == [(2, 3)] and sent == []


def test_multi_doc_chromium_picks_active_tab_and_wakes_empty_active_doc():
    from winhands import uia
    stale = n("document", "Instagram", rect=(0, 0, 1920, 877), children=[n("button", "Like")])
    active_empty = n("document", "Power Apps", rect=(0, 144, 1920, 1021), children=[])
    win = n("window", "Power Apps - Brave", rect=(0, 0, 1920, 1080), children=[stale, active_empty])
    assert uia._active_doc(win) is active_empty
    assert uia._needs_wake(win) is True                    # empty active doc must wake despite populated stale tab

    active_loaded = n("document", "Power Apps", rect=(0, 144, 1920, 1021), children=[n("button", "Apps")])
    win2 = n("window", "Power Apps - Brave", rect=(0, 0, 1920, 1080), children=[stale, active_loaded])
    assert uia._active_doc(win2) is active_loaded
    assert uia._needs_wake(win2) is False
    trimmed = uia.trim_browser_chrome(win2)
    doc_names = [c["name"] for c in trimmed["children"] if c["role"] == "document"]
    assert doc_names == ["Power Apps"]                     # inactive tab's stale document omitted from render


def test_click_prefers_zero_steal_vclick_on_chromium_tree_item_and_select_on_win32(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    selected, vclicks = [], []
    cls = ["Chrome_WidgetWin_1"]
    monkeypatch.setattr(uia, "_class_name", lambda h: cls[0])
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
    monkeypatch.setattr(uia, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(uia, "_clip_set", lambda s: clip.__setitem__(0, s))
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda *a, **kw: events.append("click"))
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: events.append(spec))
    monkeypatch.setattr(uia, "_clip_get", lambda: "prev")
    monkeypatch.setattr(uia, "_clip_set", lambda s: None)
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


def test_action_expand_chromium_combo_falls_back_to_sibling_button(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    vclicks = []
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia._u32, "IsIconic", lambda h: 0)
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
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
    monkeypatch.setattr(uia, "_class_name", lambda h: cls[0])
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia._u32, "GetForegroundWindow", lambda: 999)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(uia.inputs, "vkey", lambda *a, **kw: keys.append(a))

    d = object.__new__(uia.Desk)
    anc = {"hwnd": 9, "role": "group", "name": "TreeHost", "rect": (60, 400, 420, 1000), "scrollable": True}
    tree = {"hwnd": 9, "role": "tree", "name": "Tree", "rect": (70, 450, 400, 980), "scrollable": False}
    d.flat = {9: [anc, tree]}
    d._id = lambda i, name, role: 167
    d._checked = lambda i: (tree, {"rect": tree["rect"]})
    sp = SimpleNamespace(VerticallyScrollable=True, Scroll=lambda h, v: scrolled.append((h, v)))
    d._ctl = lambda r: SimpleNamespace(GetScrollPattern=lambda: sp if r is anc else None)

    d.scroll(167, dir="down", n=6)
    assert scrolled == [(2, 3), (2, 3)] and keys == []


def test_stale_reason_tolerates_window_relocation_between_ghost_and_screen():
    from winhands.uia import stale_reason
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

    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(uia, "_ghost_edge", lambda w, hp, skip_hwnd=0: (1919, 0))
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, IsIconic=lambda h: 1, GetWindowPlacement=get_wp,
        SetWindowPlacement=lambda h, wp: 1, ShowWindow=lambda h, c: 1,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: pos.append((h, x, y, w, hp)) or 1))
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(
        DwmSetWindowAttribute=lambda h, attr, val, sz: attrs.append((h, attr, val._obj.value)) or 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    d.ghosts, d.parker, d.last_ghost_use = {}, None, 0.0
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1" if h == 10 else "Notepad")
    assert d.ensure_ghost(10) is True
    assert d.ensure_ghost(20) is True
    assert pos[0] == (10, 1919, 0, 1600, 1040)          # Chromium at 1px virtual edge
    assert (10, 3, 1) in attrs and (10, 13, 1) not in attrs  # transitions disabled; no cross-process DWMWA_CLOAK
    assert pos[1] == (20, -16000, 0, 1600, 1000)        # Win32 at -16000
    assert (20, 3, 1) in attrs


def test_recover_ghosts_also_restores_edge_parked_chromium(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(uia, "_GHOST_DIR", tmp_path)
    monkeypatch.setattr(uia, "_alive_pid", lambda pid: False)
    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    placed, attrs = [], []

    def rect(h, r):
        if h == 10:
            r._obj.left, r._obj.right = 1919, 3519      # Monitor 1 right edge
        elif h == 12:
            r._obj.left, r._obj.right = -3519, -1919    # Monitor 2 left edge
        else:
            r._obj.left, r._obj.right = 100, 1200       # Normal on-screen window
        return 1
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1, GetWindowRect=rect, ShowWindow=lambda h, c: 1,
        SetWindowPlacement=lambda h, wp: placed.append(h) or 1, SetWindowPos=lambda *a: 1))
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(
        DwmSetWindowAttribute=lambda h, attr, val, sz: attrs.append((h, attr, val._obj.value)) or 0))
    monkeypatch.setattr(uia, "_owned_offscreen", lambda h: [])
    monkeypatch.setattr(uia, "_owned", lambda h: [])
    row = [2, 2, 0, 0, 0, 0, 0, 0, 1920, 1040]
    (tmp_path / "ghosts-111.json").write_text(uia.json.dumps({"10": row, "11": row, "12": row}), encoding="utf-8")
    assert uia.recover_ghosts() == 2
    assert placed == [10, 12] and (10, 3, 0) in attrs and (12, 3, 0) in attrs


def test_copy_timeout_returns_rec_value_without_keyerror_and_retries_2px_monaco(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    clicks, clip = [], ["user_prev"]
    monkeypatch.setattr(uia, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(uia, "_clip_set", lambda s: clip.__setitem__(0, s))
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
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
    monkeypatch.setattr(uia, "_clip_get", lambda: clip[0])
    monkeypatch.setattr(uia, "_clip_set", lambda s: clip.__setitem__(0, s))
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
    monkeypatch.setattr(g._event.__globals__["_u32"], "GetForegroundWindow", lambda: 77, raising=False)
    # Synthetic EVENT_SYSTEM_FOREGROUND from Chromium WM_ACTIVATE while real foreground is still user 77 -> ignored!
    g._event(None, 0x0003, 9, 0, 0, 0, 0)
    assert gave == [] and g.user == 77

    # User clicks a pre-existing second Brave window (same PID as driven window 9, present in d.before) -> follow, don't fight!
    from types import SimpleNamespace
    g2, gave2 = _guard(monkeypatch, fg_user=77, idle=0.1)
    g2.desk = SimpleNamespace(ghosts={9: object()}, detached={}, win=None, before={9, 12})
    monkeypatch.setattr("winhands.uia._pid_of", lambda h: 555 if h in (9, 12) else h)
    monkeypatch.setattr("winhands.uia._user_window", lambda h: True)
    g2.check(12)
    assert gave2 == [] and g2.user == 12


def test_ghost_edge_falls_back_to_monitor2_when_monitor1_fullscreen_covered(monkeypatch):
    from winhands import uia
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    # Monitor 1 right edge covered (e.g. fullscreen video), Monitor 2 left edge uncovered -> park at Mon2 left edge
    monkeypatch.setattr(uia, "_rect_covered", lambda box, target_hwnd=0: box[0] >= 0)
    assert uia._ghost_edge(1600, 1040) == (-3519, 0)
    # Neither covered -> default Monitor 1 right edge
    monkeypatch.setattr(uia, "_rect_covered", lambda box, target_hwnd=0: False)
    assert uia._ghost_edge(1600, 1040) == (1919, 0)


def test_is_occluded_detects_borderless_fullscreen_over_maximized_window_via_dwm_bounds(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [50, 9])  # fullscreen video 50 above maximized Brave 9
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")

    def fake_wrect(h, r):
        box = (0, 0, 1920, 1080) if h == 50 else (-9, -9, 1929, 1029)
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = box
        return 1

    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 77, IsIconic=lambda h: 0, GetWindowLongW=lambda h, idx: 0,
        GetWindowRect=fake_wrect))

    def fake_frame(h, r):
        box = (0, 0, 1920, 1080) if h == 50 else (0, 0, 1920, 1020)  # DWM frame excludes -9 shadow on Mon2
        r.left, r.top, r.right, r.bottom = box
        return True

    monkeypatch.setattr(uia, "_frame_rect", fake_frame)
    assert uia._is_occluded(9, ghost=False) is True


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
        ScrollIntoView=lambda: scrolled.append(r["name"])))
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
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: sent.append(("vkey", spec)))
    monkeypatch.setattr(uia.inputs, "press", lambda spec, *a, **kw: sent.append(("press", spec)))

    d = object.__new__(uia.Desk)
    d.confirmed = False
    d.win = SimpleNamespace(NativeWindowHandle=9, Name="LinkedIn - Brave", ProcessId=1)
    d.resolve = lambda target=None: d.win
    d._front = lambda w=None: None
    d._browser_key = lambda w, s, t=1: False
    d._reset_wake = lambda h=None: None
    d.foreground_info = lambda: {"title": "general - Discord", "hwnd": 77, "exe": "Discord.exe"}

    # Background Enter to Brave MUST NOT be blocked by Discord in foreground!
    d.key("enter")
    assert sent == [("vkey", "enter")]
    # Real foreground Enter MUST still be blocked by Discord in foreground!
    with pytest.raises(uia.GuardBlocked):
        d.key("enter", real=True)
    # Background Enter to WhatsApp Web tab MUST still be blocked!
    d.win = SimpleNamespace(NativeWindowHandle=9, Name="WhatsApp - Brave", ProcessId=1)
    with pytest.raises(uia.GuardBlocked):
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
    names = [x["name"] for x in uia.flatten(tree)]
    assert "Power Apps - Chrome" in names and "Guardar" in names and "HungTab" not in names


def test_ensure_ready_flushes_dirty_occluded_chromium_before_screenshot(monkeypatch):
    from winhands import uia
    pulsed = []
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_is_occluded", lambda h, ghost=False: True)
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia._u32, "GetForegroundWindow", lambda: 999)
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
        GetScrollItemPattern=lambda: SimpleNamespace(ScrollIntoView=lambda: scrolled_items.append(r["name"])))

    d.scroll(167, dir="down", n=3)
    assert scrolled_items == ["GroupPresupuesto"] and keys == []


def test_focus_guard_adopts_next_user_window_after_minimizing_watched_target(monkeypatch):
    g, gave = _guard(monkeypatch, fg_user=9, idle=0.1)  # user was watching driven window 9
    g.target = 9
    g.hwnds = set()
    minimized = []
    g.on_minimize = minimized.append
    monkeypatch.setattr(g._min_event.__globals__["_u32"], "GetForegroundWindow", lambda: 9, raising=False)
    g._min_event(None, 0x0016, 9, 0, 0, 0, 0)           # user hits minimize on Brave while watching it
    assert minimized == [9] and 9 in g.hwnds and g.user == 0
    g.check(77)                                         # Windows focuses user's PowerPoint/game 77 next
    assert g.user == 77 and gave == []                  # guard adopted 77 and stays armed!


def test_clip_save_restore_preserves_multiformat_binary_and_text():
    import ctypes
    from winhands import uia

    with uia._clip_lock(timeout=3.0):
        orig = uia._clip_save()
        try:
            custom_fmt = uia._mu.RegisterClipboardFormatW("WinhandsTestCustomFormat")
            assert custom_fmt >= 0xC000
            dib_bytes = b"\x28\x00\x00\x00FAKE_DIB_IMAGE_PAYLOAD_0123456789"
            custom_bytes = b"\x89PNG\r\n\x1a\nWINHANDS_MULTI_FORMAT_TEST"
            text_bytes = ("original multi-format text\x00").encode("utf-16-le")

            assert uia._open_clip()
            try:
                uia._mu.EmptyClipboard()
                assert uia._clip_put_bytes(13, text_bytes)
                assert uia._clip_put_bytes(8, dib_bytes)           # CF_DIB (screenshot bitmap)
                assert uia._clip_put_bytes(custom_fmt, custom_bytes)
            finally:
                uia._mu.CloseClipboard()

            snap = uia._clip_save()
            fmts = dict(snap)
            assert 13 in fmts and 8 in fmts and custom_fmt in fmts
            assert fmts[8] == dib_bytes and fmts[custom_fmt] == custom_bytes

            # Transient write overwrites clipboard and attaches Win+V history exclusion flags
            uia._clip_set_transient("temporary Power Fx formula")
            assert uia._clip_get() == "temporary Power Fx formula"
            excl_fmt = uia._mu.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
            assert uia._mu.IsClipboardFormatAvailable(excl_fmt)

            # Restore brings back text, DIB screenshot, and custom binary format byte-for-byte
            uia._clip_restore(snap)
            assert uia._clip_get() == "original multi-format text"
            assert uia._open_clip()
            try:
                h_dib = uia._mu.GetClipboardData(8)
                h_cus = uia._mu.GetClipboardData(custom_fmt)
                assert h_dib and h_cus
                p_dib = uia._mk.GlobalLock(h_dib)
                p_cus = uia._mk.GlobalLock(h_cus)
                try:
                    assert ctypes.string_at(p_dib, len(dib_bytes)) == dib_bytes
                    assert ctypes.string_at(p_cus, len(custom_bytes)) == custom_bytes
                finally:
                    uia._mk.GlobalUnlock(h_dib)
                    uia._mk.GlobalUnlock(h_cus)
            finally:
                uia._mu.CloseClipboard()

            # Empty clipboard is also preserved as genuinely empty (not left with transient text)
            assert uia._open_clip()
            try:
                uia._mu.EmptyClipboard()
            finally:
                uia._mu.CloseClipboard()
            empty_snap = uia._clip_save()
            assert empty_snap == []
            uia._clip_set_transient("should disappear")
            assert uia._clip_get() == "should disappear"
            uia._clip_restore(empty_snap)
            assert uia._clip_get() is None
        finally:
            uia._clip_restore(orig)


def test_window_locks_serialize_timeout_and_crash_recover_across_processes(tmp_path):
    import os, subprocess, sys, time
    import pytest
    from winhands import uia

    prefix = f"Local\\winhands-test-{os.getpid()}-{time.monotonic_ns()}"
    hwnd_busy = 77001
    hwnd_crash = 77002

    py = getattr(sys, "_base_executable", sys.executable) or sys.executable
    env = {**os.environ, "PYTHONPATH": str(uia.pathlib.Path(uia.__file__).resolve().parents[1])}
    # 1. Real cross-process serialization + WindowBusy timeout
    holder_code = (
        "import os, time; from winhands.uia import WindowLocks\n"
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
        wl = uia.WindowLocks(lock_dir=tmp_path, prefix=prefix)
        claim = wl.other_active(hwnd_busy)
        assert claim is not None and claim["pid"] == child_pid and claim["state"] == "busy"

        with pytest.raises(uia.WindowBusy) as exc:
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
        "import os, time; from winhands.uia import WindowLocks\n"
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
        wl2 = uia.WindowLocks(lock_dir=tmp_path, prefix=prefix)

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
    wl3 = uia.WindowLocks(lock_dir=tmp_path, prefix=prefix)
    assert wl3.read_claim(77003) is None
    assert not dead_file.exists()


def test_clip_lock_blocks_and_releases_across_processes():
    import os, subprocess, sys, time
    import pytest
    from winhands import uia

    py = getattr(sys, "_base_executable", sys.executable) or sys.executable
    env = {**os.environ, "PYTHONPATH": str(uia.pathlib.Path(uia.__file__).resolve().parents[1])}
    mname = f"Local\\winhands-clip-test-{os.getpid()}-{time.monotonic_ns()}"
    code = (
        "import time\n"
        "from winhands.uia import _clip_lock\n"
        f"with _clip_lock(timeout=2.0, name={mname!r}):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(0.45)\n"
    )
    p = subprocess.Popen([py, "-c", code], stdout=subprocess.PIPE, text=True, env=env)
    try:
        assert p.stdout.readline().strip() == "LOCKED"
        with pytest.raises(uia.WindowBusy):
            with uia._clip_lock(timeout=0.1, name=mname):
                pass
        with uia._clip_lock(timeout=2.0, name=mname):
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
    monkeypatch.setattr(uia, "_alive_pid", lambda pid: pid == peer_pid)
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia, "_pid", lambda h: 99)
    monkeypatch.setattr(uia, "_title", lambda h: "Power Apps - Brave")
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 77, IsWindow=lambda h: 1, IsIconic=lambda h: 0, IsZoomed=lambda h: 1,
        ShowWindow=lambda h, c: calls.append(("show", h, c)),
        SetWindowPlacement=lambda h, p: calls.append(("wp", h)),
    ))
    calls = []

    d = object.__new__(uia.Desk)
    d.locks = uia.WindowLocks(lock_dir=tmp_path, prefix=f"Local\\winhands-ut-{time.monotonic_ns()}")
    d.ghosts = {}
    d.last = {}
    d.canvas = {}
    d.reg = uia.Registry()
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
    d.ghosts[42] = uia._WP()
    d.unghost(42, minimize=True)
    assert calls == [] and 42 not in d.ghosts
    # unghost(minimize=False) (user summon) still restores immediately
    d.ghosts[42] = uia._WP()
    d.unghost(42, minimize=False)
    assert ("wp", 42) in calls

    # observe() surfaces the one-shot coordination note once, then owns the lock cleanly
    out1 = d.observe(42)["text"]
    assert f"note: window hwnd=42 was used" in out1 and f"pid={peer_pid}" in out1
    out2 = d.observe(42)["text"]
    assert "note: window hwnd=42 was used" not in out2
    d.unlock_windows(clear_claims=True)


def test_after_action_skips_duplicate_snapshot_when_observe_ran_after_last_action(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    snaps, sleeps = [], []
    w = SimpleNamespace(NativeWindowHandle=10, Name="Brave", ProcessId=1)
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [10])
    monkeypatch.setattr(uia, "_title", lambda h: "Brave")
    monkeypatch.setattr(uia, "_modal", lambda h: False)
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(IsWindow=lambda h: 1, GetForegroundWindow=lambda: 77,
                                                     GetAncestor=lambda h, f: h))
    monkeypatch.setattr(uia.time, "sleep", lambda s: sleeps.append(s))

    d = object.__new__(uia.Desk)
    d.win = w
    d.ghosts = {}
    d.hidden = set()
    d.before = {10}
    d.last = {}
    d.canvas = {}
    d.reg = uia.Registry()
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
    assert len(snaps) == 2 and sleeps == [0.05] and "(no change)" in out2

    # Case 3: a brand-new modal file picker appears after observe() -> after_action() STILL switches to it!
    picker = SimpleNamespace(NativeWindowHandle=20, Name="Abrir", ProcessId=1)
    d.mark()
    d.acted = True
    d.observe()
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [10, 20])
    monkeypatch.setattr(uia, "_title", lambda h: "Abrir" if h == 20 else "Brave")
    monkeypatch.setattr(uia, "_modal", lambda h: h == 20)
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: picker if h == 20 else w)
    d.resolve = lambda target=None: d.win
    out3 = d.after_action()
    assert d.win is picker and "Abrir" in out3


def test_focus_edit_wakes_occluded_chromium_and_rearms_active_on_retry(monkeypatch):
    from winhands import uia
    events = []
    attempts = [0]
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_is_occluded", lambda h, ghost=False: True)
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

    monkeypatch.setattr(uia, "_top_hwnds", lambda: [1509376, 9999] if tw.alive else [1509376])
    monkeypatch.setattr(uia, "_title", lambda h: "SoloTodo - Brave" if h == 1509376 else "")
    monkeypatch.setattr(uia, "_user_window", lambda h: True)
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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

    def keep_front(fg0, h):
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
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetForegroundWindow=lambda: 5178978, IsIconic=lambda h: 0, IsZoomed=lambda h: 1))
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia, "_pid", lambda h: 1)
    listing = d.windows()
    assert "hwnd=1509376" in listing and "hwnd=9999" not in listing


def test_slot_behind_never_promotes_non_topmost_window_behind_topmost_peer(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    calls = []
    ex_map = {9: 0x200100, 77: 0x40118, 50: 0x100}  # 77 (Velox) has WS_EX_TOPMOST (0x8); 9 & 50 do not
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        IsWindow=lambda h: 1,
        GetWindowLongW=lambda h, idx: ex_map.get(h, 0),
        SetWindowPos=lambda h, after, x, y, w, hp, fl: calls.append((h, after, fl)) or 1,
    ))
    # Slotting non-topmost 9 behind topmost 77 MUST use HWND_NOTOPMOST (-2), NEVER 77!
    uia._slot_behind(9, 77, 0, 0, 0, 0, 0x0013)
    # Slotting non-topmost 9 behind normal non-topmost 50 keeps after=50
    uia._slot_behind(9, 50, 0, 0, 0, 0, 0x0013)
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
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(
        DwmSetWindowAttribute=lambda h, attr, ptr, sz: dwm_calls.append((h, attr, ptr._obj.value)) or 0
    ))
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(uia, "_pid", lambda h: 123)
    monkeypatch.setattr(uia, "_is_occluded", lambda h, ghost=False: True)
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(uia, "_rect_covered", lambda box, target_hwnd=0: False)
    monkeypatch.setattr(uia, "_slot_behind", lambda h, after, *a: slotted.append((h, after, a)))
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(DwmSetWindowAttribute=lambda *a: 0))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (-9, -9, 1929, 1029)
        return 1

    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    # Maximized windows on both monitors cover y=0..1029, leaving y=1030..1080 uncovered behind taskbar
    monkeypatch.setattr(uia, "_rect_covered", lambda box, target_hwnd=0: box[3] <= 1029)
    # 700px-tall popup: top-aligned (0..700) is covered on both edges -> bottom-aligned (380..1080) is uncovered!
    assert uia._ghost_edge(900, 700) == (1919, 380)


def test_needs_wake_detects_blank_browser_without_document():
    from winhands import uia
    # Occluded F5 reload leaves only Brave chrome/address bar/tabs with ZERO document node
    blank_reload = n("window", "Meta Business Suite - Brave", children=[
        n("edit", "Barra de direcciones y de búsqueda"),
        n("tab item", "Meta Business Suite"),
    ])
    assert uia._needs_wake(blank_reload) is True
    loaded = n("window", "Meta Business Suite - Brave", children=[
        n("edit", "Barra de direcciones y de búsqueda"),
        n("document", "Meta Business Suite", children=[n("button", "Create reel")]),
    ])
    assert uia._needs_wake(loaded) is False
    win32_app = n("window", "Notepad", children=[n("button", "Archivo")])
    assert uia._needs_wake(win32_app) is False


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
    monkeypatch.setattr(uia._u32, "GetForegroundWindow", lambda: 77, raising=False)
    d.win = SimpleNamespace(NativeWindowHandle=9)  # targeted mid-run!
    g.desk = d
    assert 9 in g._live_hwnds()

    # Modal #32770 file picker (10, owned by 9) pops up during grace window while user moves mouse (idle=0.1)
    g.until = time.monotonic() + 30.0
    monkeypatch.setattr(uia, "_class_name", lambda h: "#32770" if h == 10 else "Chrome_WidgetWin_1")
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

    monkeypatch.setattr(uia, "_top_hwnds", lambda: [198144, 329678])
    monkeypatch.setattr(uia, "_title", lambda h: "Meta Business Suite - Brave" if h == 329678 else "Velox")
    monkeypatch.setattr(uia, "_modal", lambda h: False)
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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
        GetPattern=lambda pid: SimpleNamespace(ScrollIntoView=lambda: called.append(pid)) if pid == 10017 else None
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    d = object.__new__(uia.Desk)
    rec = {"hwnd": 9, "role": "edit", "name": "Describe your reel", "settable": True}
    d._id = lambda i, name, role: 469
    d._checked = lambda i: (rec, {"rect": (100, 300, 500, 360)})
    d._top_of = lambda r: SimpleNamespace(NativeWindowHandle=9)
    d._chat_guard = lambda w, real=False: None
    d._reset_wake = lambda h=None: None
    d._focus_edit = lambda r, lv, h: events.append(("focus_edit", h)) or True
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
    monkeypatch.setattr(uia, "_exe", lambda pid: "brave.exe")

    # 1) Enter in #32770 file picker titled "web.whatsapp.com desea abrir" MUST NOT raise GuardBlocked!
    monkeypatch.setattr(uia, "_class_name", lambda h: "#32770" if h == 6752078 else "Chrome_WidgetWin_1")
    d = object.__new__(uia.Desk)
    d.confirmed = False
    d.stop = lambda: None
    d.ghosts = {}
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
    with pytest.raises(uia.GuardBlocked):
        d.click(2)


def test_resolve_app_cmd_uses_windows_app_paths_registry(monkeypatch, tmp_path):
    from winhands import uia

    fake_brave = tmp_path / "brave.exe"
    fake_brave.write_bytes(b"")
    monkeypatch.setattr(uia.shutil, "which", lambda exe: None)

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

    monkeypatch.setattr(uia, "winreg", FakeWinreg())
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

    monkeypatch.setattr(uia, "_top_hwnds", lambda: [460938, 329678] if dlg_open[0] else [329678])
    monkeypatch.setattr(uia, "_class_name", lambda h: "#32770" if h == 460938 else "Chrome_WidgetWin_1")
    monkeypatch.setattr(uia, "_pid", lambda h: 100)
    monkeypatch.setattr(uia, "_dialog_of", lambda h: 460938 if (h == 329678 and dlg_open[0]) else 0)
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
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

    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(uia, "_top_hwnds", lambda: list(tops))
    monkeypatch.setattr(uia, "_class_name", lambda h: "Win")
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace(DwmGetWindowAttribute=fake_dwm_get))
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        IsIconic=lambda h: 0, GetWindowLongW=lambda h, idx: 0, GetWindowRect=fake_wrect,
    ))

    # Above Brave (#2), only Velox sits -> y=1029 < 1038, so target_hwnd=BRAVE is False;
    # but target_hwnd=-BRAVE checks ALL other windows (predicting HWND_BOTTOM behind TIHOST) -> True!
    assert uia._rect_covered((1919, 0, 1920, 1038), target_hwnd=BRAVE) is False
    assert uia._rect_covered((1919, 0, 1920, 1038), target_hwnd=-BRAVE) is True
    # Cloaked window on Monitor 2 is ignored -> _ghost_edge immediately picks Monitor 2 left edge!
    assert uia._ghost_edge(1938, 1038, skip_hwnd=BRAVE) == (-3857, 0)

    # Vertical union of two stacked windows on Monitor 2 covers (-1920, 0, -1919, 1038)
    tops.extend([TOP_H, BOT_H])
    assert uia._rect_covered((-1920, 0, -1919, 1038), target_hwnd=-BRAVE) is True


def test_pick_ghost_slot_falls_back_behind_fg_on_single_monitor(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    VELOX, BRAVE, TIHOST = 10, 20, 30
    rects = {VELOX: (-9, -9, 1929, 1029), BRAVE: (-9, -9, 1929, 1029), TIHOST: (0, 0, 1920, 1080)}

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = rects[h]
        return 1

    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_virtual_edge", lambda: (1919, 0, 1080))
    monkeypatch.setattr(uia, "_top_hwnds", lambda: [VELOX, BRAVE, TIHOST])
    monkeypatch.setattr(uia, "_class_name", lambda h: "Win")
    monkeypatch.setattr(uia, "_dwm", SimpleNamespace())
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        IsIconic=lambda h: 0, IsWindowVisible=lambda h: 1, GetWindowLongW=lambda h, idx: 0,
        GetWindowRect=fake_wrect, GetForegroundWindow=lambda: VELOX,
    ))

    # Single-monitor desktop where TextInputHost sits behind maximized Velox:
    # HWND_BOTTOM is covered by TextInputHost, so slot right behind Velox (z_after=VELOX) instead!
    assert uia._pick_ghost_slot(1938, 1038, h=BRAVE) == (1919, 0, VELOX, True)

    # If foreground itself is true fullscreen [0, 0, 1920, 1080] (game), NEVER slot above it -> uncovered=False
    rects[VELOX] = (0, 0, 1920, 1080)
    assert uia._pick_ghost_slot(1938, 1038, h=BRAVE)[3] is False


def test_pulse_wake_on_ghost_relocates_offscreen_without_unghosting(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    swp, unghosted = [], []
    monkeypatch.setattr(uia, "_virtual_bounds", lambda: (-1920, 0, 1920, 1080))
    monkeypatch.setattr(uia, "_pick_ghost_slot", lambda w, hp, h=0: (-3857, 0, 1, True))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    def fake_wrect(h, r):
        r._obj.left, r._obj.top, r._obj.right, r._obj.bottom = (1919, 0, 3857, 1038)
        return 1

    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetWindowRect=fake_wrect,
        SetWindowPos=lambda h, after, x, y, w, hp, fl: swp.append((h, after, x, y, w, hp)) or 1,
    ))
    d = object.__new__(uia.Desk)
    d.ghosts = {9: uia._WP()}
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
    monkeypatch.setattr(uia, "_class_name", lambda h: "Shell_TrayWnd" if h == 5 else "VeloxWin")
    monkeypatch.setattr(uia, "_u32", SimpleNamespace(
        GetAncestor=lambda h, f: h, GetCursorPos=fake_cursor,
        WindowFromPoint=lambda pt: 5, GetAsyncKeyState=lambda vk: lbtn[0],
    ))

    g = uia.FocusGuard(None)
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
    monkeypatch.setattr(uia, "_clip_save", lambda: [])
    monkeypatch.setattr(uia, "_clip_restore", lambda p: None)
    monkeypatch.setattr(uia, "_clip_set_transient", lambda t: None)
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)

    import itertools
    ticks = itertools.count(0.0, 0.2)
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(ticks))

    # First _grab_once times out (Translate popup stole keystrokes despite HasKeyboardFocus=True);
    # after gutter click (106, 126), second _grab_once succeeds with real page text!
    def fake_clip_get():
        clip_reads[0] += 1
        return "Full Claude Academy page text" if clicks else None

    monkeypatch.setattr(uia, "_clip_get", fake_clip_get)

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
    monkeypatch.setattr(uia, "_clip_get", lambda: None)
    assert d.copy(169) == ""


def test_rec_rejects_single_char_string_id_with_find_raw_hint():
    import pytest
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
    d.reg.rec[1] = {"hwnd": 9, "role": "window", "name": "Brave"}
    d.reg.current[9] = {1}
    with pytest.raises(uia.StaleTarget, match="raw=True"):
        d._rec("1")


def test_semantic_id_lookup_refreshes_when_cached_element_is_stale():
    from winhands import uia

    d = object.__new__(uia.Desk)
    d.reg = uia.Registry()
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



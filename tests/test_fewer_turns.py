"""What cost agents extra turns: call shapes they write by habit, errors without a clue, blind sleeps."""
from types import SimpleNamespace

import pytest

import winhands
from winhands import inputs, server, uia


def _node(i, name, role="button", rect=(10, 100, 80, 130), **kw):
    return {"rid": (i,), "role": role, "name": name, "value": "", "rect": rect, "focused": False, "enabled": True,
            "selected": None, "checked": None, "expanded": None, "settable": False, "scrollable": False,
            "invoke": True, "sel_ok": False, "toggle_ok": False, "expand_ok": False, "legacy": False, "cls": "",
            "el": None, "children": [], **kw}


class Clock:
    def __init__(self, monkeypatch):
        self.t = 1000.0
        self.slept = []
        monkeypatch.setattr(uia.time, "sleep", self.sleep)
        monkeypatch.setattr(uia.time, "time", lambda: self.t)
        monkeypatch.setattr(uia.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(uia.time, "perf_counter", lambda: self.t)

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


@pytest.fixture
def desk(monkeypatch):
    """A Desk over window 10 whose successive snapshots are d.screens (the last one stays)."""
    clock = Clock(monkeypatch)
    w = SimpleNamespace(NativeWindowHandle=10, Name="Studio - Brave")
    monkeypatch.setattr(winhands.winapi, "_top_hwnds", lambda: [10])
    monkeypatch.setattr(winhands.winapi, "_title", lambda h: "Studio - Brave")
    monkeypatch.setattr(winhands.winapi, "_modal", lambda h: False)
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "brave.exe")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 1)
    monkeypatch.setattr(winhands.desk_tree, "canvas_like", lambda *a: False)
    d = object.__new__(uia.Desk)
    d.win, d.ghosts, d.hidden, d.before = w, {}, set(), {10}
    d.last, d.canvas, d.flat, d.reg, d.done_flag = {}, {}, {}, winhands.tree.Registry(), False
    d.stop = d.check_ghosts = lambda: None
    d.auto = SimpleNamespace(ControlFromHandle=lambda h: w if h == 10 else None)
    d.resolve = lambda target=None: w
    d._alive = lambda x: x is not None
    d._target_lost = lambda: False
    d._wins = lambda: {10: w}
    d._reset_wake = lambda h: None
    d.clock, d.snaps, d.snap_cost = clock, 0, 0.0
    d.screens = [[_node(2, "Guardar")]]

    def snap(win):
        items = d.screens[min(d.snaps, len(d.screens) - 1)]
        d.snaps += 1
        clock.t += d.snap_cost
        root = _node(1, "Studio", "window", (0, 0, 1200, 800), children=list(items))
        flat = [root, *items]
        d.reg.assign(10, flat)
        d.flat[10] = flat
        return [root], flat

    d._snap = snap
    d.mark()
    return d


# --- names: accents, odd spaces and names copied from a cut tree line ---

@pytest.mark.parametrize("asked, real", [
    ("Anadir etiqueta", "Añadir etiqueta"),
    ("Opción única", "Opcion\u00a0única"),
    ("Uso de memoria elevado del informe mensual de ventas (edición…",
     "Uso de memoria elevado del informe mensual de ventas (edición) - pestaña"),
])
def test_a_name_that_differs_only_in_accents_spaces_or_a_cut_end_is_found(desk, asked, real):
    desk.screens = [[_node(2, "Otra cosa"), _node(3, real)]]
    assert desk.reg.rec[desk._id(None, asked, "button")]["name"] == real


@pytest.mark.parametrize("asked, there", [("Sí", ["Siguiente", "Cerrar sesión"]), ("Edicion", ["Edición avanzada"]),
                                          ("Configurar…", ["Configurar impresora"]),
                                          ("Informe mensual de ventas - …", ["Informe mensual de ventas - enero",
                                                                             "Informe mensual de ventas - febrero"])])
def test_a_loose_name_never_picks_another_element(desk, asked, there):
    from winhands import cdp
    desk.screens = [[_node(i + 2, t) for i, t in enumerate(there)]]
    with pytest.raises(LookupError):
        desk._id(None, asked, None)
    assert winhands.tree.loose_hits(desk.screens[0], asked) == [] and cdp.loose_hits is winhands.tree.loose_hits


def test_a_cut_name_with_several_candidates_lists_them(desk):
    cut = "Informe mensual de ventas de la zona norte y la zona sur - m…"
    names = [cut[:-1] + "arzo", cut[:-1] + "ayo"]
    desk.screens = [[_node(i + 2, t) for i, t in enumerate(names)]]
    with pytest.raises(LookupError) as e:
        desk._id(None, cut, None)
    assert all(t in str(e.value) for t in names)


def test_the_exact_name_in_a_new_dialog_beats_a_loose_one_in_the_window(desk):
    dialog = SimpleNamespace(NativeWindowHandle=20, Name="Dialogo")
    desk._wins = lambda: {10: desk.win, 20: dialog}
    desk._claimed = desk._not_ours = lambda *a: False
    main = desk._snap

    def snap(w):
        if w is not dialog:
            return main(w)
        flat = [_node(50, "Público")]
        desk.reg.assign(20, flat)
        return flat, flat

    desk._snap, desk.screens = snap, [[_node(2, "Publico")]]
    assert desk.reg.rec[desk._id(None, "Público", None)]["name"] == "Público" and desk.win is dialog


def test_the_exact_name_wins_over_a_loose_one(desk):
    desk.screens = [[_node(2, "Papa"), _node(3, "Papá")]]
    ids = desk.find(name="Papá", raw=True)
    assert [desk.reg.rec[i]["name"] for i in ids] == ["Papá"]


def test_a_loose_match_never_comes_from_an_old_snapshot(desk):
    desk.screens = [[_node(2, "Publico")], [_node(3, "Público")]]
    desk.observe()
    assert [desk.reg.rec[i]["name"] for i in desk.find(name="Público", raw=True)] == ["Público"]


def test_a_short_cut_name_is_not_a_wildcard(desk):
    desk.screens = [[_node(2, "Guardar"), _node(3, "Guía")]]
    assert desk.find(name="Gu…", raw=True) == []


# --- errors that say what is there ---

def test_a_missing_name_lists_the_similar_ones(desk):
    desk.screens = [[_node(2, "Guardar cambios"), _node(3, "Salir"), _node(4, "Subir archivo")]]
    with pytest.raises(LookupError) as e:
        desk._id(None, "Subir archivos", "button")
    assert 'button "Subir archivo"' in str(e.value) and "Salir" not in str(e.value)


def test_a_wait_that_times_out_lists_the_similar_ones(desk):
    desk.screens = [[_node(2, "Ingresar proyecto nuevo")]]
    with pytest.raises(TimeoutError) as e:
        desk.wait_for("Ingresar Nuevo Proyecto", timeout=1)
    assert 'button "Ingresar proyecto nuevo"' in str(e.value)


def test_find_keeps_its_plain_none(desk):
    desk.screens = [[_node(2, "Subir archivo")]]
    assert desk.find(name="Subir archivos") == "(none)"


# --- wait only as long as needed ---

def test_a_name_that_the_last_action_opens_is_waited_for(desk):
    desk.screens = [[_node(2, "Menu")], [_node(2, "Menu")], [_node(2, "Menu"), _node(3, "Borrar fila")]]
    desk.acted = True                                       # click("Menu")
    desk.acted = True                                       # click("Borrar fila") starts
    assert desk.reg.rec[desk._id(None, "Borrar fila", None)]["name"] == "Borrar fila"
    assert sum(desk.clock.slept) < 1


def test_without_a_recent_action_a_missing_name_fails_at_once(desk):
    desk.acted = True
    with pytest.raises(LookupError):
        desk._id(None, "Nada", None)
    assert desk.clock.slept == []
    desk.clock.t += 60
    desk.acted = True
    with pytest.raises(LookupError):
        desk._id(None, "Nada", None)
    assert desk.clock.slept == []


def test_after_a_wait_in_vain_the_next_missing_name_fails_at_once(desk):
    desk.acted = True
    for name in ("Nada", "Tampoco"):                        # try: click("Nada") except: click("Tampoco")
        desk.acted = True
        with pytest.raises(LookupError):
            desk._id(None, name, None)
    assert sum(desk.clock.slept) < 3.5


def test_the_wait_for_a_name_has_an_end(desk):
    desk.acted = True
    desk.acted = True
    t0 = desk.clock.t
    with pytest.raises(LookupError):
        desk._id(None, "Nada", None)
    assert 2 <= desk.clock.t - t0 <= 3.5


def test_an_action_without_visible_effect_yet_gets_a_second_look(desk):
    desk.screens = [[_node(2, "Menu")], [_node(2, "Menu")], [_node(2, "Menu"), _node(3, "Borrar fila")]]
    desk.observe()
    desk.acted = True
    out = desk.after_action()
    assert '+ ' in out and "Borrar fila" in out and sum(desk.clock.slept) < 1


def test_a_heavy_window_is_not_read_again_for_the_second_look(desk):
    desk.snap_cost = 2.0
    desk.observe()
    desk.acted = True
    assert "(no change)" in desk.after_action()
    assert desk.snaps == 2


def test_wait_for_gone(desk):
    desk.screens = [[_node(2, "Cargando")], [_node(2, "Cargando")], [_node(3, "Listo")]]
    assert desk.wait_for("Cargando", gone=True, timeout=5) is True
    desk.snaps, desk.screens = 0, [[_node(2, "Cargando")]]
    with pytest.raises(TimeoutError, match="still"):
        desk.wait_for("Cargando", gone=True, timeout=1)


@pytest.mark.parametrize("name, gone", [("Cargando", True), ("Listo", False)])
def test_a_wait_wakes_a_background_page_that_shows_an_old_tree(desk, monkeypatch, name, gone):
    monkeypatch.setattr(inputs, "virtual", True)
    desk.screens, woken = [[_node(2, "Cargando")]], []

    def wake(h):
        woken.append(h)
        desk.screens = [[_node(3, "Listo")]]

    desk._reset_wake = wake
    assert desk.wait_for(name, gone=gone, timeout=5) and woken == [10]


def test_wait_for_gone_does_not_trust_a_page_that_is_blank_for_a_moment(desk):
    desk.screens = [[_node(2, "Cargando")], [], [_node(2, "Cargando")], [_node(2, "Cargando")], [_node(3, "Listo")]]
    assert desk.wait_for("Cargando", gone=True, timeout=5) is True
    assert desk.snaps >= 6


def test_wait_for_gone_ignores_a_page_that_stays_blank(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.desk_tree, "_needs_wake", lambda tree: not tree["children"])
    monkeypatch.setattr(uia, "_needs_wake", lambda tree: not tree["children"])
    desk.screens = [[_node(2, "Cargando")]] + [[]] * 5 + [[_node(2, "Cargando")]] * 2 + [[_node(3, "Listo")]]
    assert desk.wait_for("Cargando", gone=True, timeout=5) is True and desk.snaps >= 10


def test_wait_for_gone_on_a_page_that_never_fills_in(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.desk_tree, "_needs_wake", lambda tree: True)
    monkeypatch.setattr(uia, "_needs_wake", lambda tree: True)
    desk.screens = [[_node(2, "Cargando")], [_node(3, "Mapa")]]
    t0 = desk.clock.t
    assert desk.wait_for("Cargando", gone=True, timeout=20) is True and desk.clock.t - t0 < 4


def test_gone_ignores_a_similar_name_that_stays(desk):
    desk.screens = [[_node(2, "Público"), _node(3, "Publico")], [_node(3, "Publico")]]
    assert desk.wait_for("Público", gone=True, timeout=3) is True


def test_copies_of_missing_names_do_not_wait_one_after_another(desk):
    t0 = desk.clock.t
    for name in ("Uno", "Dos", "Tres"):
        with pytest.raises(LookupError):
            desk.copy(name=name)
    assert desk.clock.t - t0 < 1


def test_the_nodes_of_an_inactive_tab_are_left_out():
    lost, shown = _node(3, "Lista"), _node(5, "Lista")
    old = _node(2, "Correo", "document", (0, 90, 1200, 800), children=[lost])
    new = _node(4, "Agenda", "document", (0, 90, 1200, 800), children=[shown])
    root = _node(1, "Agenda - Brave", "window", (0, 0, 1200, 800), children=[old, new])
    kept = winhands.tree._active_nodes([root, old, lost, new, shown])
    assert [id(n) for n in kept] == [id(root), id(new), id(shown)]


class COMError(Exception):
    pass


def _gone(h):
    raise COMError(-2147220991, "Un evento no pudo invocar a ninguno de los subscriptores", None)


def test_a_closed_window_is_told_as_closed_not_as_a_com_error(desk):
    del desk.__dict__["resolve"], desk.__dict__["_wins"]
    desk.auto = SimpleNamespace(ControlFromHandle=_gone, GetRootControl=lambda: SimpleNamespace(GetChildren=lambda: []))
    with pytest.raises(LookupError, match="closed"):
        desk.resolve(1247102)
    assert desk._wins() == {}                               # closed while the open windows were being listed


def test_the_report_names_the_window_in_front_but_never_reads_it(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77, IsWindow=lambda h: h == 77))
    desk.acted, desk.snaps = True, 0
    desk._alive, desk._target_lost, desk._live_owner = (lambda w: False), (lambda: True), (lambda: 0)
    out = desk.after_action()
    assert out.startswith("target window closed") and "hwnd=77" in out and desk.snaps == 0


def test_a_closed_dialog_does_not_go_on_in_a_window_of_another_session(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(IsWindow=lambda h: True))
    desk.__dict__.update(_dialog_owners={10: 77}, _win_hwnd=10)
    desk._claimed = lambda h: True
    assert desk._live_owner() == 0
    desk._claimed = lambda h: False
    assert desk._live_owner() == 77


def test_a_focus_that_arrives_late_is_not_a_failure(desk):
    desk._focus_edit = lambda *a: False
    desk._still_focused = lambda rec: True
    desk._wait_focus = lambda rec, timeout=0: timeout > 1
    desk._require_focus({"role": "edit"}, {}, 10)
    desk._wait_focus = lambda rec, timeout=0: False
    with pytest.raises(winhands.common.FocusFailed):
        desk._require_focus({"role": "edit"}, {}, 10)


def test_closing_a_notice_is_not_risky_whatever_it_says():
    assert not winhands.tree.risky("Cerrar notificación Publish successful") and not winhands.tree.risky("Close notification")
    for name in ("Cerrar aviso y eliminar cuenta", "Close notification and delete account", "Cerrar aviso, eliminar todo",
                 "Close notification - Delete account", "Cerrar aviso para eliminar la cuenta",
                 "Dismiss notification or delete", "Close notification (delete all)"):
        assert winhands.tree.risky(name), name
    assert winhands.tree.risky("Cerrar y enviar") and winhands.tree.risky("Close and delete") and winhands.tree.risky("Publish")


def test_paste_takes_a_window_and_run_has_the_usual_modules(ns, monkeypatch):
    got = []
    monkeypatch.setattr(ns["desk"], "paste", lambda *a, **k: got.append((a, k)), raising=False)
    monkeypatch.setattr(ns["desk"], "resolve", lambda h: SimpleNamespace(NativeWindowHandle=h), raising=False)
    exec("paste('x', hwnd=10); assert time.time() and re.search('a', 'a') and json.dumps(1)", ns)
    assert got == [(("x",), {"replace": False, "hwnd": 10})]

    def denied(h):
        raise PermissionError("denylist")
    monkeypatch.setattr(ns["desk"], "resolve", denied, raising=False)
    with pytest.raises(PermissionError):
        exec("paste('x', hwnd=11)", ns)
    assert len(got) == 1


def test_gone_ignores_another_element_that_contains_the_name(desk):
    page = _node(3, "Publicar todo")
    desk.screens = [[_node(2, "Publicar"), page], [page]]
    assert desk.wait_for("Publicar", gone=True, timeout=3) is True


def test_gone_goes_on_when_the_label_is_drawn_again_with_more_text(desk):
    again = _node(7, "Cargando 40%")
    desk.screens = [[_node(2, "Cargando")], [again], [again], [again], [again], [_node(3, "Listo")]]
    assert desk.wait_for("Cargando", gone=True, timeout=5) is True and desk.snaps >= 7


def test_gone_ends_in_time_when_a_blank_page_stops_answering(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.desk_tree, "_needs_wake", lambda tree: True)
    monkeypatch.setattr(uia, "_needs_wake", lambda tree: True)
    desk.screens = [[_node(2, "Cargando")], [_node(3, "Mapa")]]
    snap = desk._snap
    desk._snap = lambda w: snap(w) if desk.snaps < 2 else _gone(10)
    t0 = desk.clock.t
    with pytest.raises(TimeoutError):
        desk.wait_for("Cargando", gone=True, timeout=5)
    assert desk.clock.t - t0 < 8


def test_after_a_splash_window_closes_the_work_goes_on_in_the_window_before(desk):
    main, splash = desk.win, SimpleNamespace(NativeWindowHandle=20, Name="Cargando")

    def gone(*a):
        desk.win = splash
        return True
    desk._wait_gone, desk._alive = gone, lambda w: w is main
    assert desk.wait_for("Cargando", gone=True) is True and desk.win is main


def test_half_given_places_are_refused(ns, monkeypatch):
    monkeypatch.setattr(inputs, "virtual", True)
    with pytest.raises(ValueError, match="both"):
        ns["wheel"](-3, 500)
    with pytest.raises(ValueError, match="hwnd"):
        exec("paste('x', name='Notas', hwnd=10)", ns)


def test_a_chained_click_waits_for_the_exact_name_before_taking_one_that_contains_it(desk):
    page, item = _node(2, "Duplicar todo"), _node(3, "Duplicar")
    desk.screens = [[page], [page], [page, item]]
    desk.observe()
    desk.acted = True                                       # click("Menu")
    desk.acted = True
    assert desk.reg.rec[desk._id(None, "Duplicar", None)]["name"] == "Duplicar"
    desk.screens, t0 = [[page]], desk.clock.t               # it never comes: a part of a name still works, soon
    desk.flat.clear()
    assert desk.reg.rec[desk._id(None, "Duplicar", None)]["name"] == "Duplicar todo" and desk.clock.t - t0 < 1


def test_a_chained_step_waits_for_the_window_that_replaces_a_closed_one(desk):
    desk.screens = [[_node(3, "Documento nuevo")]]
    find, opens = desk.find, desk.clock.t + 0.8

    def later(**k):
        if desk.clock.t < opens:
            raise inputs.TargetClosed()
        return find(**k)
    desk.find, desk.acted = later, True
    desk.acted = True
    assert desk.reg.rec[desk._id(None, "Documento nuevo", None)]["name"] == "Documento nuevo"
    opens = float("inf")
    with pytest.raises(inputs.TargetClosed):
        desk._id(None, "Documento nuevo", None)


def test_wait_for_drops_a_similar_name_once_its_window_closed(desk, monkeypatch):
    closes = desk.clock.t + 0.3

    def find(**k):
        if desk.clock.t >= closes:
            raise inputs.TargetClosed()
        return [2]
    desk.find = find
    monkeypatch.setattr(desk, "_only_loose", lambda ids, name: bool(ids))
    monkeypatch.setattr(desk, "_target_lost", lambda: True)
    with pytest.raises(inputs.TargetClosed):
        desk.wait_for("Informacion", timeout=2)


def test_gone_waits_while_an_iframe_of_winhands_own_browser_is_blank(monkeypatch):
    from winhands import cdp
    clock, c = Clock(monkeypatch), cdp.CDPDesk()
    c.active, reads = {"target_id": "t"}, []

    def find(**k):
        reads.append(1)
        n = len(reads)
        frame = {"role": "document", "children": [] if 2 <= n <= 4 else [1]}
        c.flat["t"] = [{"role": "document", "children": [frame]}, frame]
        return [7] if n == 1 or n == 5 else []
    c.find, c._only_loose = find, lambda *a: False
    c.reg.rec[7] = {"rid": 7, "role": "text", "name": "Cargando"}
    assert c.wait_for("Cargando", gone=True, timeout=9) is True and len(reads) == 7


def test_gone_ignores_a_neighbour_that_was_drawn_again(desk):
    desk.screens = [[_node(2, "Publicar"), _node(3, "Publicar todo")], [_node(9, "Publicar todo")]]
    assert desk.wait_for("Publicar", gone=True, timeout=3) is True


def test_gone_goes_on_while_the_same_element_only_changes_its_text(desk):
    desk.screens = [[_node(2, "Cargando")], *[[_node(2, "Cargando 2 de 3")]] * 4, [_node(3, "Listo")]]
    assert desk.wait_for("Cargando", gone=True, timeout=5) is True and desk.snaps >= 7


def test_a_chained_step_wakes_a_covered_page_that_shows_an_old_tree(desk):
    menu, new, woken = _node(2, "Menu"), _node(3, "Borrar fila"), []
    desk.screens = [[menu]]

    def wake():
        woken.append(1)
        desk.screens = [[menu, new]]
    desk._wake_again = wake
    desk.acted = True
    desk.acted = True
    assert desk.reg.rec[desk._id(None, "Borrar fila", None)]["name"] == "Borrar fila" and woken == [1]


def test_a_window_that_closes_during_the_second_look_is_told_as_closed(desk):
    desk.observe()
    desk.acted, t0 = True, desk.clock.t
    desk._alive = lambda w: desk.clock.t < t0 + 0.2         # it takes 200 ms to close
    desk._live_owner = lambda: 0
    desk._target_lost = lambda: not desk._alive(desk.win)
    assert desk.after_action().startswith("target window closed")


def test_wait_for_gone_when_its_window_closes(desk):
    def closed(*a, **k):
        raise inputs.TargetClosed()
    desk.find = closed
    assert desk.wait_for("Cargando", gone=True, timeout=1) is True


def test_gone_right_after_a_click_gives_the_spinner_time_to_show_up(desk):
    desk.acted = True
    desk.screens = [[_node(3, "Lista")]] * 4 + [[_node(2, "Cargando")]] * 3 + [[_node(3, "Lista")]]
    assert desk.wait_for("Cargando", gone=True, timeout=5) is True and desk.snaps >= 9


def test_gone_on_a_slow_window_is_not_reported_as_still_there(desk):
    desk.screens, desk.snap_cost = [[_node(3, "Lista")]], 2.0
    assert desk.wait_for("Cargando", gone=True, timeout=1) is True


def test_the_exact_name_still_opening_beats_a_loose_one_already_there(desk):
    old, new = _node(2, "Publico"), _node(3, "Público")
    desk.screens = [[old], [old], [old, new]]
    desk.acted = True
    desk.acted = True
    assert desk.reg.rec[desk._id(None, "Público", None)]["name"] == "Público"
    desk.snaps = 0
    assert desk.reg.rec[desk.wait_for("Público", timeout=5)]["name"] == "Público"


def test_a_wait_settles_for_the_loose_name_when_the_exact_one_never_comes(desk):
    desk.screens = [[_node(2, "Publico")]]
    t0 = desk.clock.t
    assert desk.reg.rec[desk.wait_for("Público", timeout=20)]["name"] == "Publico" and desk.clock.t - t0 < 4
    assert desk.reg.rec[desk.wait_for("Público", timeout=1)]["name"] == "Publico"


def test_the_second_look_keeps_a_notice_that_is_told_once(desk):
    desk.observe()
    told = ["the user moved the window"]
    desk.locks = SimpleNamespace(pop_notice=lambda h: told.pop() if told else None, other_active=lambda h: False)
    desk.acted = True
    out = desk.after_action()
    assert "note: the user moved the window" in out and desk.snaps == 3


def test_reading_waits_too_and_does_not_spend_the_wait_of_the_next_action(desk):
    menu, new = _node(2, "Menu"), _node(3, "Borrar fila")
    desk.screens = [[menu], [menu], [menu, new]]
    desk.acted = True                                       # click("Menu"), the first action of the session
    desk._checked = lambda i: (_ for _ in ()).throw(KeyError(i))
    with pytest.raises(KeyError):                           # found, then read
        desk.info(name="Borrar fila")
    with pytest.raises(LookupError):
        desk.info(name="Nada")
    assert desk.__dict__["_acted_at"] is not None


def test_gone_of_a_role_edit_ignores_the_address_bar(desk, monkeypatch):
    monkeypatch.setattr(uia.Desk, "_is_address_bar", staticmethod(lambda r: r.get("name") == "Barra"))
    bar, field = _node(2, "Barra", "edit"), _node(3, "Motivo", "edit")
    desk.screens = [[bar, field], [bar]]
    assert desk.wait_for(role="edit", gone=True, timeout=3) is True


def test_gone_when_the_tab_of_winhands_own_browser_closes(monkeypatch):
    from winhands import cdp
    c = cdp.CDPDesk()
    c.active = {"target_id": "t"}

    def snap():
        c.active = None
        raise LookupError("no browser tab attached")
    c._snap = snap
    assert c.wait_for("Conectando", gone=True, timeout=1) is True


def test_scroll_without_an_element_scrolls_the_page_and_never_clicks(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77))
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(inputs, "vclick_at", lambda *a, **k: pytest.fail("clicked the page"))
    done = []
    pat = SimpleNamespace(VerticallyScrollable=True, Scroll=lambda *a, waitTime: done.append(a))
    doc = _node(5, "Pagina", "document", (0, 90, 1200, 800), scrollable=True)
    desk._checked = lambda i, **k: ({**desk.reg.rec[i], "hwnd": 10}, {"rect": (0, 0, 1200, 800)})
    desk._live = lambda rec: {}
    monkeypatch.setattr(winhands.desk_tree, "stale_reason", lambda *a, **k: None)
    monkeypatch.setattr(winhands.desk_mouse, "stale_reason", lambda *a, **k: None)
    desk._ctl = lambda rec: SimpleNamespace(GetScrollPattern=lambda: pat if rec["name"] == "Pagina" else None)
    wide = _node(7, "Ancho", "document", (0, 0, 1200, 800), scrollable=True)  # larger, but does not scroll up or down
    desk.screens = [[wide, doc, _node(6, "Lista", "list", (0, 100, 200, 300), scrollable=True)]]
    desk.scroll(dir="down", n=3)
    assert done == [(2, 3)]
    desk.screens, desk.flat = [[_node(6, "Pagar")]], {}
    with pytest.raises(LookupError, match="say what to scroll"):
        desk.scroll(dir="down")
    with pytest.raises(ValueError, match="up"):
        desk.scroll(5, "right")


def test_the_wait_counts_from_the_end_of_a_slow_action(ns, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(server.time, "perf_counter", lambda: clock[0])
    ns["calls"].clear()
    clock[0] = 107.0                                       # open_url() took 7 s
    ns["open_url"]("https://x")
    assert vars(ns["desk"])["_acted_at"] == 107.0


def test_winhands_own_browser_waits_and_hints_too(desk):
    from winhands import cdp
    c = cdp.CDPDesk()
    c.active = {"target_id": "t"}
    c.screens, c.n = [[_node(2, "Menu")], [_node(2, "Menu")], [_node(2, "Menu"), _node(3, "Borrar fila")]], 0

    def snap():
        flat = c.screens[min(c.n, len(c.screens) - 1)]
        c.n += 1
        c.reg.assign("t", flat)
        c.flat["t"] = flat
        return None, flat

    c._snap = snap
    c.acted = True
    c.acted = True
    assert c._rec(None, "Borrar fila")["name"] == "Borrar fila"
    with pytest.raises(LookupError, match='similar: .*"Borrar fila"'):
        c._rec(None, "Borrar filas")
    assert c.wait_for("Menu", timeout=1) and sum(desk.clock.slept) < 4
    c.screens = [[_node(3, "Borrar fila")]]
    assert c.wait_for("Menu", gone=True, timeout=1) is True


# --- call shapes ---

@pytest.fixture
def ns(monkeypatch):
    calls = []

    class FakeDesk:
        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            return lambda *a, **k: calls.append((name, a, k))

    monkeypatch.setattr(server.memory, "load_skills", lambda ns: [])
    monkeypatch.setattr(inputs, "vwheel", lambda *a, **k: calls.append(("vwheel", a, k)))
    out = server._namespace(FakeDesk(), c=SimpleNamespace(active=None, running=lambda: False))
    out["calls"] = calls
    return out


@pytest.mark.parametrize("code, want", [
    ("find('Deshacer (Ctrl+Z)', role='menu item', raw=True)", ("find", ("menu item", "Deshacer (Ctrl+Z)", True, False))),
    ("find('Deshacer')", ("find", (None, "Deshacer", False, False))),
    ("find('button')", ("find", ("button", None, False, False))),
    ("find('button', 'Guardar')", ("find", ("button", "Guardar", False, False))),
    ("set_value('Voz 3', id=368)", ("set_value", (368, "Voz 3", None, None))),
    ("set_value(368, 'Voz 3')", ("set_value", (368, "Voz 3", None, None))),
    ("scroll(245, dir='up', amount=20)", ("scroll", (245, "up", 20, None, None, False))),
    ("scroll(800, id=67)", ("scroll", (67, "down", 8, None, None, False))),
    ("scroll(5, id=67)", ("scroll", (67, "down", 5, None, None, False))),
    ("scroll('up', 4, name='Lista')", ("scroll", (None, "up", 4, "Lista", None, False))),
    ("scroll('down', 500, id=67)", ("scroll", (67, "down", 5, None, None, False))),
    ("scroll('down', 50)", ("scroll", (None, "down", 50, None, None, False))),
    ("scroll('up', id=67)", ("scroll", (67, "up", 3, None, None, False))),
    ("scroll('up', 4, id=67)", ("scroll", (67, "up", 4, None, None, False))),
    ("scroll(800, 'up', id=67)", ("scroll", (67, "up", 8, None, None, False))),
    ("scroll('Up', 4, id=67)", ("scroll", (67, "up", 4, None, None, False))),
    ("scroll(67, amount=90)", ("scroll", (67, "down", 1, None, None, False))),
    ("scroll(277, 'down', 8)", ("scroll", (277, "down", 8, None, None, False))),
])
def test_call_shapes_reach_the_desk(ns, code, want):
    exec(code, ns)
    name, args, kw = ns["calls"][-1]
    assert (name, args) == want and not kw


@pytest.mark.parametrize("code", ["set_value(368, 'Voz 3', id=368)", "scroll(1, 'up', 3, id=67)"])
def test_values_that_fit_nowhere_are_refused_not_dropped(ns, code):
    with pytest.raises(TypeError, match="too many"):
        exec(code, ns)
    assert ns["calls"] == []


def test_wheel_at_a_point_of_a_background_page_says_what_to_use(ns, monkeypatch):
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a: 10)
    monkeypatch.setattr(inputs, "_child_target", lambda h, x, y: h)
    monkeypatch.setattr(inputs, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(inputs, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77))
    with pytest.raises(ValueError, match="scroll"):
        ns["wheel"](-8, 2650, 450)


def test_a_negative_scroll_amount_is_refused_because_its_direction_is_a_guess(ns):
    with pytest.raises(ValueError, match="dir="):
        ns["scroll"](-300, id=67)
    assert ns["calls"] == []


def test_wait_for_passes_gone_on(ns):
    ns["wait_for"]("Novedades", gone=True, timeout=5)
    assert ns["calls"][-1] == ("wait_for", ("Novedades", None, 5), {"gone": True})


def test_wheel_takes_a_point(ns, monkeypatch):
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "_resolve_hwnd_at", lambda *a: 0)
    ns["wheel"](-8, 2650, 450)
    assert ns["calls"][-1][1] == (-8, 2650, 450)
    ns["wheel"](-3)
    assert ns["calls"][-1][1][0] == -3


def test_long_page_key_names():
    assert inputs._vk_of("pagedown")[0] == 0x22 and inputs._vk_of("PageUp")[0] == 0x21
    assert inputs.SCAN["pagedown"] == inputs.SCAN["pgdn"]
    assert winhands.browser.browser_action("ctrl+pagedown") == ("tab", "next") and winhands.browser.browser_action("ctrl+pageup") == ("tab", "prev")


# --- tabs of the user's browser ---

def _with_tabs(desk, monkeypatch):
    monkeypatch.setattr(uia.Desk, "_is_strip_tab", staticmethod(lambda h, y: y < 90))
    desk.screens = [[_node(2, "Correo", "tab item", (10, 10, 90, 40), selected=True),
                     _node(3, "Studio", "tab item", (90, 10, 180, 40)),
                     _node(4, "Pestaña de la página", "tab item", (10, 300, 90, 330))]]


def test_observe_tabs_lists_the_tabs_of_the_window_asked_for(desk, monkeypatch):
    _with_tabs(desk, monkeypatch)
    own = SimpleNamespace(running=lambda: False, tabs=lambda: "(winhands' browser is not running)", active=None)
    monkeypatch.setitem(server.state, "desk", desk)
    monkeypatch.setitem(server.state, "cdp", own)
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    out = server._observe_body(10, "tabs", None, False, False, 4, .25, 1280)[0]
    assert '"Correo"' in out and '"Studio"' in out and "Pestaña de la página" not in out and "not running" not in out


def test_observe_tabs_without_a_target_keeps_winhands_own_browser_first(desk, monkeypatch):
    _with_tabs(desk, monkeypatch)
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    own = SimpleNamespace(running=lambda: True, tabs=lambda: "own tabs", active=None)
    assert server._tabs_text(desk, own, None) == "own tabs"
    own.running = lambda: False
    assert '"Correo"' in server._tabs_text(desk, own, None)


def test_observe_tabs_never_adopts_the_window_in_front_when_the_target_closed(desk, monkeypatch):
    _with_tabs(desk, monkeypatch)
    desk._target_lost = lambda: True
    before = desk.win
    with pytest.raises(inputs.TargetClosed):
        server._tabs_text(desk, None, None)
    assert desk.win is before and desk.snaps == 0


def test_after_observe_tabs_a_click_goes_to_that_window(desk, monkeypatch):
    _with_tabs(desk, monkeypatch)
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    gone = []
    own = SimpleNamespace(running=lambda: True, active={"target_id": "t"}, match_tab=lambda t: None,
                          detach_active=lambda: gone.append(1))
    assert '"Correo"' in server._tabs_text(desk, own, "Brave") and gone == [1]


def test_observe_tabs_does_not_hide_what_the_last_action_changed(desk, monkeypatch):
    _with_tabs(desk, monkeypatch)
    desk.observe()
    desk.acted = True
    desk.screens = [desk.screens[0] + [_node(9, "Falta un dato", "text", (10, 400, 90, 430))]]
    desk.browser_tabs(10)
    assert "Falta un dato" in desk.after_action()


def test_observe_tabs_of_a_window_that_is_no_browser_says_so(desk, monkeypatch):
    monkeypatch.setattr(winhands.winapi, "_exe", lambda pid: "notepad.exe")
    monkeypatch.setattr(server, "_overlay_on", lambda d: None)
    out = server._tabs_text(desk, None, 10)
    assert "not a browser" in out and desk.snaps == 0


# --- observe() inside run() with the options of the observe tool ---

def test_observe_inside_run_takes_a_shot(monkeypatch):
    seen, said = [], []
    monkeypatch.setattr(server, "_observe_body",
                        lambda *a: seen.append(a) or ["shot 1: x", server.Image(data=b"jpg", format="jpeg")])
    monkeypatch.setattr(server.vision, "pending", [])
    out = server._echoing_observe(SimpleNamespace(), said.append)(5, mode="shot", grid=False)
    assert seen[0][:5] == (5, "shot", None, False, False)
    assert out == "shot 1: x" and server.vision.pending == [(b"jpg", "shot 1: x")]


def test_observe_both_inside_run_returns_the_whole_tree_to_the_code(monkeypatch):
    def body(*a):
        a[8].append("line 1\nline 400")
        return ["line 1\n... +399 lines", "shot 1: x", server.Image(data=b"jpg", format="jpeg")]
    monkeypatch.setattr(server, "_observe_body", body)
    monkeypatch.setattr(server.vision, "pending", [])
    said = []
    out = server._echoing_observe(SimpleNamespace(), said.append)(5, mode="both", quiet=True)
    assert "line 400" in out and said == []

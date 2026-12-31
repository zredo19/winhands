import json, socket, struct, threading, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
import winhands
from winhands import cdp, server, uia, vision


# ---------- pure helpers ----------

def test_parse_active_port_and_ws_url():
    assert cdp.parse_active_port("9222\n/devtools/browser/abc-123\n") == (9222, "/devtools/browser/abc-123")
    assert cdp.parse_active_port("bad\n/path") is None
    assert cdp.parse_active_port("9222\nno-leading-slash") is None
    assert cdp.parse_ws_url("ws://127.0.0.1:9222/devtools/browser/xyz") == ("127.0.0.1", 9222, "/devtools/browser/xyz")
    with pytest.raises(ValueError):
        cdp.parse_ws_url("http://127.0.0.1:9222")


def test_key_specs_are_windows_keys_without_editing_commands():
    ev = cdp.parse_key_spec("ctrl+a")  # the page maps ctrl+a/c/v itself on Windows: no `commands` (no double paste)
    assert ev["modifiers"] == 2 and ev["key"] == "a" and ev["code"] == "KeyA" and ev["windowsVirtualKeyCode"] == 65
    assert "text" not in ev and "commands" not in ev
    z = cdp.parse_key_spec("ctrl+shift+z")
    assert z["modifiers"] == 10 and z["key"] == "Z" and "commands" not in z
    ent = cdp.parse_key_spec("enter")
    assert ent["key"] == "Enter" and ent["windowsVirtualKeyCode"] == 13 and ent["text"] == "\r"
    assert "text" not in cdp.parse_key_spec("ctrl+enter")          # a chord types nothing
    sp = cdp.parse_key_spec("ctrl+space")
    assert sp["modifiers"] == 2 and sp["code"] == "Space" and "text" not in sp
    assert cdp.parse_key_spec("shift+a")["text"] == "A"
    assert cdp.parse_key_spec("ctrl++")["key"] == "+" and cdp.parse_key_spec("+")["text"] == "+"
    assert cdp.parse_key_spec("Control+comma")["code"] == "Comma"
    with pytest.raises(ValueError):
        cdp.parse_key_spec("hyper+a")
    with pytest.raises(ValueError):
        cdp.parse_key_spec("")


def test_key_events_press_and_release_modifiers_in_order():
    evs = cdp.key_events("ctrl+shift+s")
    assert [(e["type"], e["key"], e["modifiers"]) for e in evs] == [
        ("rawKeyDown", "Control", 2), ("rawKeyDown", "Shift", 10), ("rawKeyDown", "S", 10),
        ("keyUp", "S", 10), ("keyUp", "Shift", 2), ("keyUp", "Control", 0)]
    assert [e["type"] for e in cdp.key_events("a")] == ["keyDown", "keyUp"]      # text keys: keyDown carries text
    assert "text" not in cdp.key_events("a")[1]


def test_char_events_type_any_character():
    down, up = cdp.char_events(" ")
    assert down["type"] == "keyDown" and down["text"] == " " and down["code"] == "Space" and "text" not in up
    assert cdp.char_events("Q")[0]["key"] == "Q" and cdp.char_events("Q")[0]["code"] == "KeyQ"
    n = cdp.char_events("ñ")[0]
    assert n["text"] == "ñ" and n["key"] == "ñ" and n["modifiers"] == 0
    assert cdp.char_events(";")[0]["code"] == "Semicolon"


def test_probe_points_start_at_the_centre_and_stay_inside():
    pts = cdp.probe_points((100, 200, 180, 230))
    assert pts[0] == (140, 215)
    assert len(pts) == len(set(pts)) and all(100 <= x <= 180 and 200 <= y <= 230 for x, y in pts)
    assert cdp.probe_points((5, 5, 6, 6))[0] == (5.5, 5.5)


def test_trivial_urls_hold_no_work():
    for u in ("about:blank", "", "chrome://newtab/", "brave://newtab/", "https://login.microsoftonline.com/x/oauth2"):
        assert cdp.trivial_url(u)
    assert not cdp.trivial_url("https://make.powerapps.com/e/env/canvas/?action=edit")


def test_launch_args_headless_profile_ua_and_never_the_users_profile(tmp_path):
    a = cdp.launch_args("brave.exe", "brave", tmp_path / "brave", True, (), 158)
    assert f"--user-data-dir={tmp_path / 'brave'}" in a and "--remote-debugging-port=0" in a
    assert "--headless=new" in a and "--disable-blink-features=AutomationControlled" in a
    assert any(x.startswith("--user-agent=") and "Chrome/158.0.0.0" in x and "Headless" not in x for x in a)
    assert a[-1] == "about:blank"
    v = cdp.launch_args("brave.exe", "brave", tmp_path / "brave", False, ["https://a", ""], None)
    assert "--headless=new" not in v and "--new-window" in v and v[-1] == "https://a"
    assert not any(x.startswith("--user-agent=") for x in v)
    assert cdp.user_agent("edge", 158).endswith("Edg/158.0.0.0")


def test_own_browser_lives_in_winhands_home(tmp_path, monkeypatch):
    monkeypatch.setattr(cdp, "HOME", tmp_path)
    monkeypatch.setattr(cdp, "find_exe", lambda kind: "C:/fake/brave.exe")
    ob = cdp.OwnBrowser("brave")
    assert ob.dir == tmp_path / "brave" and ob.endpoint() is None and ob.state() == {}
    ob.dir.mkdir()
    (ob.dir / "DevToolsActivePort").write_text("1\n/devtools/browser/x")  # stale file: nobody answers on port 1
    assert ob.endpoint() is None


def _ws_frame(opcode, payload, fin=True):
    hdr = bytearray([(0x80 if fin else 0x00) | opcode])
    n = len(payload)
    if n < 126:
        hdr.append(n)
    elif n < 65536:
        hdr.append(126)
        hdr += struct.pack("!H", n)
    else:
        hdr.append(127)
        hdr += struct.pack("!Q", n)
    return bytes(hdr) + payload


def _read_masked(conn):
    def recv(n):
        data = b""
        while len(data) < n:
            data += conn.recv(n - len(data))
        return data
    b1, b2 = recv(2)
    ln = b2 & 0x7F
    if ln == 126:
        ln = struct.unpack("!H", recv(2))[0]
    elif ln == 127:
        ln = struct.unpack("!Q", recv(8))[0]
    mask = recv(4)
    return b1 & 0x0F, bytes(b ^ mask[i & 3] for i, b in enumerate(recv(ln)))


def _ws_server(script):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def worker():
        conn, _ = srv.accept()
        req = b""
        while b"\r\n\r\n" not in req:
            req += conn.recv(4096)
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        try:
            script(conn)
        finally:
            conn.close()
            srv.close()
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return srv.getsockname()[1], t


def test_ws_client_roundtrip_fragmented_ping_big_frames_and_events():
    big = "x" * 70000  # 64-bit length frames both ways

    def script(conn):
        op, raw = _read_masked(conn)
        msg = json.loads(raw.decode())
        assert msg["params"]["blob"] == big                       # client masking of a big frame is right
        conn.sendall(_ws_frame(9, b"hi"))
        assert _read_masked(conn) == (10, b"hi")                  # ping -> pong
        conn.sendall(_ws_frame(1, json.dumps({"method": "Target.attachedToTarget", "params": {"sessionId": "o1"}}).encode()))
        resp = json.dumps({"id": msg["id"], "result": {"ok": big}}).encode()
        conn.sendall(_ws_frame(1, resp[:10], fin=False) + _ws_frame(0, resp[10:], fin=True))
    port, t = _ws_server(script)
    events = []
    cli = cdp.CDPClient("127.0.0.1", port, "/devtools/browser/test")
    cli.on_event = events.append
    res = cli.call("Test.ping", {"blob": big})
    cli.close()
    t.join(2)
    assert res == {"ok": big}
    assert events and events[0]["method"] == "Target.attachedToTarget"


def test_ws_client_call_stops_when_a_dialog_blocks_it_and_skips_its_late_answer():
    def script(conn):
        _, raw = _read_masked(conn)
        first = json.loads(raw.decode())
        conn.sendall(_ws_frame(1, json.dumps({"method": "Page.javascriptDialogOpening",
                                              "params": {"type": "beforeunload"}}).encode()))
        _, raw2 = _read_masked(conn)
        second = json.loads(raw2.decode())
        conn.sendall(_ws_frame(1, json.dumps({"id": first["id"], "result": {"late": True}}).encode()))
        conn.sendall(_ws_frame(1, json.dumps({"id": second["id"], "result": {"ok": 1}}).encode()))
    port, t = _ws_server(script)
    seen = []
    cli = cdp.CDPClient("127.0.0.1", port, "/p")
    cli.on_event = seen.append
    with pytest.raises(cdp.Interrupted):
        cli.call("Page.navigate", {"url": "x"}, until=lambda: bool(seen))
    assert cli.call("Runtime.evaluate") == {"ok": 1}              # the late answer of the first call is skipped
    cli.close()
    t.join(2)


def test_ws_client_guard_holds_renderer_commands_while_a_dialog_is_up():
    got = []

    def script(conn):
        for _ in range(3):
            _, raw = _read_masked(conn)
            msg = json.loads(raw.decode())
            got.append(msg["method"])
            if msg["method"] == "Input.dispatchMouseEvent":  # the click opens a dialog: no answer until it closes
                conn.sendall(_ws_frame(1, json.dumps({"method": "Page.javascriptDialogOpening", "sessionId": "S1",
                                                      "params": {"type": "alert"}}).encode()))
                continue
            conn.sendall(_ws_frame(1, json.dumps({"id": msg["id"], "result": {}}).encode()))
    port, t = _ws_server(script)
    up = []
    cli = cdp.CDPClient("127.0.0.1", port, "/p")
    cli.on_event = lambda ev: up.append(ev["method"])
    cli.guard = lambda: bool(up)
    cli.call("Target.getTargets")
    with pytest.raises(cdp.Interrupted) as e:
        cli.call("Input.dispatchMouseEvent", {"type": "mouseReleased"}, session_id="S1")
    assert e.value.sent                                           # it reached the page, which opened the dialog
    with pytest.raises(cdp.Interrupted) as e:                     # renderer-bound while it is up: never sent
        cli.call("DOM.getBoxModel", {"backendNodeId": 1}, session_id="S1")
    assert not e.value.sent
    cli.call("Page.handleJavaScriptDialog", {"accept": True}, session_id="S1")  # the browser answers that one
    cli.close()
    t.join(2)
    assert got == ["Target.getTargets", "Input.dispatchMouseEvent", "Page.handleJavaScriptDialog"]


def test_ws_client_raises_cdp_errors():
    def script(conn):
        _, raw = _read_masked(conn)
        msg = json.loads(raw.decode())
        conn.sendall(_ws_frame(1, json.dumps({"id": msg["id"], "error": {"code": -32000, "message": "No node"}}).encode()))
    port, t = _ws_server(script)
    cli = cdp.CDPClient("127.0.0.1", port, "/p")
    with pytest.raises(cdp.CDPError) as e:
        cli.call("DOM.getContentQuads")
    assert "No node" in e.value.message
    cli.close()
    t.join(2)


# ---------- accessibility trees ----------

def _ax(nid, role, name="", kids=(), bid=None, **kw):
    n = {"nodeId": nid, "role": {"value": role}, "childIds": list(kids)}
    if name:
        n["name"] = {"value": name}
    if bid is not None:
        n["backendDOMNodeId"] = bid
    n.update(kw)
    return n


def test_build_ax_tree_maps_roles_prunes_redundant_text_and_unwraps_ignored():
    raw = [
        _ax("1", "RootWebArea", "Power Apps Studio", ["2", "3", "6"], bid=1),
        _ax("2", "generic", kids=["4"], ignored=True),
        _ax("4", "button", "Publish", ["5"], bid=101),
        _ax("5", "StaticText", "Publish"),
        _ax("3", "textbox", "Formula", bid=102, value={"value": "If(x, 1, 2)"},
            properties=[{"name": "focused", "value": {"value": True}}]),
        _ax("6", "StaticText", "Ready"),
    ]
    tree = cdp.build_ax_tree(raw, session_id="s1", frame_id="f1")
    flat = winhands.tree.flatten(tree)
    roles = [(n["role"], n["name"], n["value"]) for n in flat]
    assert roles[0] == ("document", "Power Apps Studio", "")
    assert ("button", "Publish", "") in roles and ("edit", "Formula", "If(x, 1, 2)") in roles
    assert ("text", "Publish", "") not in roles and ("text", "Ready", "") in roles
    edit = next(n for n in flat if n["role"] == "edit")
    assert edit["focused"] and edit["settable"] and edit["backend_id"] == 102 and edit["session_id"] == "s1"
    assert cdp.ax_role_name(raw[2]) == ("button", "Publish")


def test_build_ax_tree_budget_and_frame_placeholders():
    raw = [_ax("1", "RootWebArea", "Shell", ["2", "3"], bid=1), _ax("2", "Iframe", "Studio", bid=20),
           _ax("3", "button", "Main", bid=30)]
    tree = cdp.build_ax_tree(raw, "S1", "M", owners={20}, collapse=False)
    assert [k["role"] for k in tree["children"]] == ["frame-ref", "button"]
    sub = cdp.build_ax_tree([_ax("a", "RootWebArea", "Studio", ["b"], bid=2), _ax("b", "button", "Save", bid=3)],
                            "S2", "F1")
    cdp.splice_frames(tree, {20: sub})
    assert [(n["role"], n["name"]) for n in winhands.tree.flatten(tree)] == [
        ("document", "Shell"), ("document", "Studio"), ("button", "Save"), ("button", "Main")]
    many = [_ax("1", "RootWebArea", "Big", [str(i) for i in range(2, 50)], bid=1)] + \
           [_ax(str(i), "button", f"b{i}", bid=i) for i in range(2, 50)]
    assert len(winhands.tree.flatten(cdp.build_ax_tree(many, max_nodes=10))) <= 11


# ---------- the browser desk, on a scripted CDP ----------

class FakeCli:
    closed = False

    def __init__(self, handlers=None):
        self.handlers, self.calls, self.on_event = dict(handlers or {}), [], None

    def call(self, method, params=None, session_id=None, timeout=10.0, until=None):
        params = params or {}
        self.calls.append((method, params, session_id))
        h = self.handlers.get(method)
        r = h(params, session_id) if callable(h) else (h if h is not None else {})
        if isinstance(r, Exception):
            raise r
        return r

    def pump(self, timeout=0.0):
        pass

    def close(self):
        self.closed = True

    def sent(self, method):
        return [(p, s) for m, p, s in self.calls if m == method]

    def mouse(self, kind="mousePressed"):
        return [(p["x"], p["y"]) for p, _ in self.sent("Input.dispatchMouseEvent") if p["type"] == kind]


def _node(bid, role, name, sid="S1", value=""):
    return {"rid": ("cdp", sid, "f", bid), "role": role, "name": name, "value": value, "rect": (0, 0, 0, 0),
            "focused": False, "enabled": True, "selected": None, "checked": None, "expanded": None,
            "settable": role == "edit", "scrollable": False, "invoke": False, "backend_id": bid,
            "session_id": sid, "frame_id": "f", "children": []}


def _desk(handlers, nodes, title="Studio", url="https://make.powerapps.com/e/x"):
    c = cdp.CDPDesk(deny=["bitwarden", "bank"])
    c.cli = FakeCli(handlers)
    c.kind, c.mode = "brave", "invisible"
    c.active = {"target_id": "T1", "session_id": "S1", "title": title, "url": url}
    c.reg.assign("T1", nodes)
    c.flat["T1"] = nodes
    return c, {n["backend_id"]: c.reg.id_of(n) for n in nodes}


def _same_ax(nodes):
    """getPartialAXTree answering with what the snapshot says (the element did not change)."""
    by = {n["backend_id"]: n for n in nodes}
    role_raw = {"button": "button", "edit": "textbox", "dialog": "dialog", "text": "StaticText", "combo box": "combobox"}

    def h(p, s):
        n = by[p["backendNodeId"]]
        return {"nodes": [_ax("x", role_raw[n["role"]], n["name"], bid=n["backend_id"])]}
    return h


def _quad(x0, y0, x1, y1):
    return {"quads": [[x0, y0, x1, y0, x1, y1, x0, y1]]}


def _metrics(sx, sy, w=1500, h=900):
    return {"cssLayoutViewport": {"pageX": sx, "pageY": sy, "clientWidth": w, "clientHeight": h}}


def test_click_hit_tests_in_document_coordinates_and_clicks_the_viewport_point():
    nodes = [_node(7, "button", "Save")]

    def hit(p, s):  # the button's centre is at viewport (140, 215); the page is scrolled 1000 px down
        return {"backendNodeId": 7 if (p["x"], p["y"]) == (140, 1215) else 99}
    c, ids = _desk({"Accessibility.getPartialAXTree": _same_ax(nodes), "DOM.getContentQuads": _quad(100, 200, 180, 230),
                    "Page.getLayoutMetrics": _metrics(0, 1000), "DOM.getNodeForLocation": hit}, nodes)
    c.click(ids[7])
    assert c.cli.mouse() == [(140, 215)]
    assert c.acted


def test_click_refuses_a_covered_element_and_names_the_cover():
    nodes = [_node(7, "button", "Save"), _node(99, "dialog", "Unsaved changes")]

    def fn(p, s):
        return {"result": {"value": False}}  # the hit node is not inside the button
    c, ids = _desk({"Accessibility.getPartialAXTree": _same_ax(nodes), "DOM.getContentQuads": _quad(100, 200, 180, 230),
                    "Page.getLayoutMetrics": _metrics(0, 0), "DOM.getNodeForLocation": {"backendNodeId": 99},
                    "DOM.resolveNode": {"object": {"objectId": "o"}}, "Runtime.callFunctionOn": fn}, nodes)
    with pytest.raises(cdp.Covered) as e:
        c.click(ids[7])
    assert f'{ids[99]} dialog "Unsaved changes"' in str(e.value)
    assert c.cli.mouse() == []                                    # nothing was clicked


def test_click_refuses_an_element_that_changed_since_the_snapshot():
    nodes = [_node(7, "button", "Screen2")]
    c, ids = _desk({"Accessibility.getPartialAXTree": {"nodes": [_ax("x", "button", "Screen3", bid=7)]}}, nodes)
    with pytest.raises(winhands.common.StaleTarget, match="Screen3"):
        c.click(ids[7])
    c.cli.handlers["Accessibility.getPartialAXTree"] = {"nodes": [_ax("x", "button", "Screen2", bid=7, ignored=True)]}
    with pytest.raises(winhands.common.StaleTarget, match="hidden"):
        c.click(ids[7])
    with pytest.raises(winhands.common.StaleTarget):
        c.click(12345)                                            # not an id of the latest snapshot
    assert c.cli.mouse() == []


def test_click_in_a_cross_origin_frame_checks_its_iframe_in_the_parent():
    nodes = [_node(5, "button", "Save", sid="O1")]
    main_hit = {"id": 50}

    def owner(p, s):
        assert (p["frameId"], s) == ("F1", "S1")
        return {"backendNodeId": 50}

    def metrics(p, s):
        return _metrics(0, 300) if s == "S1" else _metrics(0, 40, 485, 300)

    def hit(p, s):
        if s == "O1":   # frame-local centre (35, 30) + the frame's own scroll (40)
            return {"backendNodeId": 5 if (p["x"], p["y"]) == (35, 70) else 1}
        return {"backendNodeId": main_hit["id"] if (p["x"], p["y"]) == (435, 430) else 2}
    c, ids = _desk({"Accessibility.getPartialAXTree": _same_ax(nodes), "DOM.getFrameOwner": owner,
                    "DOM.getBoxModel": {"model": {"content": [400, 100, 900, 100, 900, 700, 400, 700],
                                                  "border": [388, 88, 912, 88, 912, 712, 388, 712]}},
                    "Page.getLayoutMetrics": metrics, "DOM.getContentQuads": _quad(10, 20, 60, 40),
                    "DOM.getNodeForLocation": hit, "DOM.resolveNode": {"object": {"objectId": "o"}},
                    "Runtime.callFunctionOn": {"result": {"value": False}}}, nodes)
    c.frames = {"O1": {"target_id": "F1", "parent": "S1", "url": "https://studio", "ready": True}}
    c.click(ids[5])
    assert c.cli.mouse() == [(435, 130)]                          # tab viewport point, sent to the tab's session
    assert all(s == "S1" for _, s in c.cli.sent("Input.dispatchMouseEvent"))
    # its <iframe> was scrolled into view in the parent (rect relative to the iframe's border box: border + padding 12)
    assert ({"backendNodeId": 50, "rect": {"x": 22, "y": 32, "width": 50, "height": 20}}, "S1") in         c.cli.sent("DOM.scrollIntoViewIfNeeded")
    # and the parent painted before the click point was measured (the browser routes clicks by the painted frame)
    names = [m if m != "Runtime.evaluate" else p.get("expression") for m, p, _ in c.cli.calls]
    assert names.index(cdp._JS_PAINT) < names.index("DOM.getNodeForLocation")
    main_hit["id"] = 77                                           # an overlay of the shell page covers the iframe
    with pytest.raises(cdp.Covered):
        c.click(ids[5])
    assert c.cli.mouse() == [(435, 130)]


def _typing_desk(focus_state, extra=None):
    nodes = [_node(8, "edit", "Formula")]
    seen = {"focus": focus_state}

    def fn(p, s):
        if "activeElement" in p["functionDeclaration"]:
            return {"result": {"value": seen["focus"]}}
        return {"result": {"value": False}}
    handlers = {"Accessibility.getPartialAXTree": _same_ax(nodes), "DOM.resolveNode": {"object": {"objectId": "o"}},
                "Runtime.callFunctionOn": fn, **(extra or {})}
    return (*_desk(handlers, nodes), seen)


def _keys_sent(c):
    return [(p["type"], p["key"]) for p, _ in c.cli.sent("Input.dispatchKeyEvent")]


def test_type_into_a_field_replaces_its_text():
    c, ids, _ = _typing_desk(3)  # focus already in the field, and it is editable
    c.type("Navigate(Screen2)", id=ids[8])
    assert ("rawKeyDown", "a") in _keys_sent(c)                   # ctrl+a first ...
    assert [p["text"] for p, _ in c.cli.sent("Input.insertText")] == ["Navigate(Screen2)"]  # ... then the text
    assert c.cli.mouse() == []


def test_multiline_text_is_pasted_from_the_browsers_own_clipboard():
    c, ids, _ = _typing_desk(3, {"Runtime.evaluate": {"result": {"value": 1}}})
    c.set_value(ids[8], "If(x,\n  1,\n  2)")
    ev = c.cli.sent("Runtime.evaluate")
    assert ev and "navigator.clipboard.writeText" in ev[0][0]["expression"] and '"If(x,\\n  1,\\n  2)"' in ev[0][0]["expression"]
    assert c.cli.sent("Input.insertText") == []
    keys = _keys_sent(c)
    assert keys.count(("rawKeyDown", "v")) == 1 and ("rawKeyDown", "a") in keys
    c.mode = "visible"                                            # a visible browser shares the user's clipboard
    c.cli.calls.clear()
    c.set_value(ids[8], "a\nb")
    assert c.cli.sent("Runtime.evaluate") == [] and [p["text"] for p, _ in c.cli.sent("Input.insertText")] == ["a\nb"]


def test_type_refuses_a_field_that_does_not_take_the_focus():
    c, ids, seen = _typing_desk(0, {"DOM.getContentQuads": {"quads": []}})
    with pytest.raises(winhands.common.StaleTarget):                          # not rendered: nothing typed
        c.type("x", id=ids[8])
    c.cli.handlers["DOM.getContentQuads"] = _quad(0, 0, 10, 10)
    c.cli.handlers["Page.getLayoutMetrics"] = _metrics(0, 0)
    c.cli.handlers["DOM.getNodeForLocation"] = {"backendNodeId": 8}
    seen["focus"] = 1                                             # focused, but not a text field
    with pytest.raises(ValueError, match="not a text field"):
        c.type("x", id=ids[8])
    assert c.cli.sent("Input.insertText") == []


def test_type_without_target_needs_a_focused_text_field():
    c, _, _ = _typing_desk(0, {"Runtime.evaluate": {"result": {"value": "body"}}})
    with pytest.raises(LookupError, match="no text field"):
        c.type("hola")
    c.cli.handlers["Runtime.evaluate"] = {"result": {"value": "edit"}}
    c.type("hola")
    assert [p["text"] for p, _ in c.cli.sent("Input.insertText")] == ["hola"]


def test_guards_denylist_risky_clicks_chat_enter_and_dialogs():
    nodes = [_node(1, "button", "Publish")]
    c, ids = _desk({"Accessibility.getPartialAXTree": _same_ax(nodes)}, nodes, title="WhatsApp Web",
                   url="https://web.whatsapp.com")
    with pytest.raises(PermissionError):
        c._guard_tab("Bitwarden Vault", "https://vault.bitwarden.com")
    with pytest.raises(winhands.common.GuardBlocked):
        c.click(ids[1])
    with pytest.raises(winhands.common.GuardBlocked):
        c.type("hello", enter=True)
    with pytest.raises(winhands.common.GuardBlocked):
        c.key("ctrl+enter")
    assert c.cli.mouse() == [] and c.cli.sent("Input.dispatchKeyEvent") == []
    c.dlg = {"type": "beforeunload", "message": "Leave?", "_session": "S1"}
    with pytest.raises(RuntimeError, match="beforeunload"):       # a waiting dialog blocks every other action
        c.key("esc")
    assert "beforeunload" in c.observe()["text"]                  # ... but observe() reports it
    with pytest.raises(winhands.common.GuardBlocked):                         # leaving loses unsaved edits: ask first
        c.dialog(True)
    assert c.dialog(False).endswith("dismissed") and c.dlg is None
    c.dlg = {"type": "confirm", "message": "Delete?", "_session": "S1"}
    assert c.dialog(True).endswith("accepted")
    assert c.cli.sent("Page.handleJavaScriptDialog") == [({"accept": False}, "S1"), ({"accept": True}, "S1")]


def _clickable_desk(nodes, mouse):
    return _desk({"Accessibility.getPartialAXTree": _same_ax(nodes), "DOM.getContentQuads": _quad(100, 200, 180, 230),
                  "Page.getLayoutMetrics": _metrics(0, 0), "DOM.getNodeForLocation": {"backendNodeId": 7},
                  "Input.dispatchMouseEvent": mouse}, nodes)


def test_a_click_the_page_answers_with_a_dialog_returns_and_an_alert_is_accepted():
    nodes = [_node(7, "button", "Next")]
    opens = {"type": "confirm", "message": "Really?"}

    def mouse(p, s):
        if p["type"] == "mouseReleased":                          # the click handler opens a dialog
            c.dlg = {**opens, "_session": "S1"}
            return cdp.Interrupted("Input.dispatchMouseEvent")
        return {}
    c, ids = _clickable_desk(nodes, mouse)
    out = c.click(ids[7])
    assert "confirm" in out and "Really?" in out and c.dlg     # stays up: dialog(True/False) decides
    assert c.cli.sent("Page.handleJavaScriptDialog") == []
    c.dlg, opens = None, {"type": "alert", "message": "Saved"}
    assert c.click(ids[7]) is None and c.dlg is None
    assert c.cli.sent("Page.handleJavaScriptDialog") == [({"accept": True}, "S1")]
    assert "Saved" in c._pop_notes()


def test_a_dialog_that_beats_the_click_stops_it_with_a_clear_error():
    nodes = [_node(7, "button", "Next")]

    def mouse(p, s):
        if p["type"] == "mouseMoved":                             # the page opened a dialog on its own meanwhile
            c.dlg = {"type": "confirm", "message": "Session expired?", "_session": "S1"}
            return cdp.Interrupted("Input.dispatchMouseEvent")
        return {}
    c, ids = _clickable_desk(nodes, mouse)
    with pytest.raises(cdp.PageDialog, match="stopped part-way.*Session expired"):
        c.click(ids[7])
    assert c.cli.mouse() == []                                    # never pressed


def test_keys_and_text_cut_short_by_a_dialog():
    c, ids, _ = _typing_desk(3)
    at = {"key": "Control"}

    def keys(p, s):
        if p["key"] == at["key"] and p["type"] != "keyUp":
            c.dlg = {"type": "confirm", "message": "Leave?", "_session": "S1"}
            return cdp.Interrupted("Input.dispatchKeyEvent")
        return {}
    c.cli.handlers["Input.dispatchKeyEvent"] = keys
    with pytest.raises(cdp.PageDialog):                           # ctrl went down, s never did
        c.key("ctrl+s")
    c.dlg, at["key"] = None, "s"
    assert "Leave?" in c.key("ctrl+s")                            # the page answered ctrl+s itself
    c.dlg, at["key"] = None, "-"

    def insert(p, s):                                             # the text makes the page show an alert
        c.dlg = {"type": "alert", "message": "Invalid", "_session": "S1"}
        return cdp.Interrupted("Input.insertText")
    c.cli.handlers["Input.insertText"] = insert
    with pytest.raises(cdp.PageDialog, match="stopped part-way"):  # Enter was never pressed: say so
        c.type("x", id=ids[8], enter=True)
    assert c.dlg is None and not [k for k in _keys_sent(c) if k[1] == "Enter"]
    assert c.type("x", id=ids[8]) is None                         # without Enter the text was all there is


def test_alerts_are_accepted_on_their_own_and_reported():
    c, _ = _desk({}, [_node(1, "button", "Ok")])
    c.dlg = {"type": "alert", "message": "Saved", "_session": "S1"}
    c._act()
    assert c.dlg is None and "Saved" in c._pop_notes()


def test_session_tree_splices_same_process_and_cross_origin_frames_where_their_iframes_sit():
    def frame_tree(p, s):
        if s == "S1":
            return {"frameTree": {"frame": {"id": "M"}, "childFrames": [{"frame": {"id": "C1"}}]}}
        return {"frameTree": {"frame": {"id": "F1"}}}

    def owner(p, s):
        return {"backendNodeId": {"C1": 20, "F1": 30}[p["frameId"]]}

    def ax(p, s):
        fid = p.get("frameId")
        if (s, fid) == ("S1", "M"):
            return {"nodes": [_ax("1", "RootWebArea", "Shell", ["2", "3", "4"], bid=1),
                              _ax("2", "Iframe", "Child", bid=20), _ax("3", "Iframe", "Studio", bid=30),
                              _ax("4", "button", "Main", bid=40)]}
        if (s, fid) == ("S1", "C1"):
            return {"nodes": [_ax("1", "RootWebArea", "Child", ["2"], bid=21), _ax("2", "button", "In frame", bid=22)]}
        return {"nodes": [_ax("1", "RootWebArea", "Studio", ["2"], bid=1), _ax("2", "button", "Save", bid=2)]}
    c, _ = _desk({"Page.getFrameTree": frame_tree, "DOM.getFrameOwner": owner, "Accessibility.getFullAXTree": ax,
                  "Target.getTargetInfo": {"targetInfo": {"title": "Shell", "url": "https://make.powerapps.com"}}}, [])
    c.frames = {"O1": {"target_id": "F1", "parent": "S1", "url": "https://studio", "ready": True}}
    tree, flat = c._snap()
    assert [(n["role"], n["name"], n["session_id"]) for n in flat] == [
        ("document", "Shell", "S1"), ("document", "Child", "S1"), ("button", "In frame", "S1"),
        ("document", "Studio", "O1"), ("button", "Save", "O1"), ("button", "Main", "S1")]
    save = next(n for n in flat if n["name"] == "Save")
    assert c.find(name="Save", raw=True) == [c.reg.id_of(save)]
    studio = next(n for n in flat if n["name"] == "Studio")
    assert c.find(name="Studio", raw=True) == []                  # a page title is not content to wait for ...
    assert c.find(role="document", name="Studio", raw=True) == [c.reg.id_of(studio)]  # ... unless asked by role


def test_attaching_again_invalidates_old_ids():
    nodes = [_node(7, "button", "Save")]
    c, ids = _desk({"Target.attachToTarget": {"sessionId": "S2"}}, nodes)
    c.detach_active()
    c.attach({"targetId": "T1", "title": "Studio", "url": "https://make.powerapps.com/e/x"})
    with pytest.raises(winhands.common.StaleTarget):
        c._rec(ids[7])


# ---------- server routing ----------

class FakeCDP:
    def __init__(self, calls, active=True):
        self.calls = calls
        self.active = {"target_id": "T1", "session_id": "S1", "title": "Power Apps",
                       "url": "https://make.powerapps.com"} if active else None

    def __getattr__(self, name):
        def f(*a, **k):
            self.calls.append((f"cdp.{name}", a))
            return 123
        return f

    def detach_active(self):
        self.calls.append(("cdp.detach",))
        self.active = None

    def match_tab(self, target):
        return {"targetId": "T2"} if target == "Power Apps" else None


class FakeDesk:
    def __init__(self, calls):
        self.calls = calls

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((f"desk.{name}", a))


def test_namespace_routes_to_the_browser_tab_while_one_is_attached(monkeypatch):
    from winhands import memory
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    calls = []
    ns = server._namespace(FakeDesk(calls), FakeCDP(calls))
    ns["click"](name="Save", role="button")
    ns["type"]("If(x,1,2)", id=5)
    ns["key"]("ctrl+s")
    assert ns["js"]("1+1") == 123
    ns["app"]("notepad.exe")   # a desktop helper detaches the tab
    ns["click"](name="File")
    assert [x[0] for x in calls] == ["cdp.click", "cdp.type", "cdp.key", "cdp.js", "cdp.detach", "desk.app",
                                     "desk.click"]
    assert calls[0][1] == (None, "Save", "button", "left", False, False)


def test_click_xy_goes_where_its_shot_was_taken(monkeypatch):
    from winhands import memory, inputs
    monkeypatch.setattr(memory, "load_skills", lambda ns: [])
    monkeypatch.setattr(vision, "SHOTS", {})
    real = []
    monkeypatch.setattr(inputs, "click_at", lambda *a, **k: real.append(a))
    calls = []
    c = FakeCDP(calls)
    ns = server._namespace(FakeDesk(calls), c)
    vision.SHOTS[1] = vision.Shot(1, (0, 0, 1600, 1000), 1.25, 0, (1280, 800), "tab:T1")
    vision.SHOTS[2] = vision.Shot(2, (0, 0, 1920, 1080), 1.5, 0, (1280, 720))
    assert ns["click_xy"](100, 100, shot=1) == (125, 125) and calls[-1] == ("cdp.click_at", (125, 125, "left", 1))
    ns["click_xy"](100, 100, shot=2)
    assert real == [(150, 150, "left", 1)]                        # a screen shot clicks the screen
    c.active["target_id"] = "T9"
    with pytest.raises(LookupError):                              # that tab is not attached any more
        ns["click_xy"](100, 100, shot=1)


def test_observe_targets_route_to_winhands_tabs_only_by_name(monkeypatch):
    calls = []
    c = FakeCDP(calls, active=False)
    assert server._cdp_route(None, c, None) is False
    assert server._cdp_route(None, c, "tab:Studio") is True and calls[-1] == ("cdp.tab", ("Studio",))
    assert server._cdp_route(None, c, "Power Apps") is True and calls[-1] == ("cdp.attach", ({"targetId": "T2"},))
    assert server._cdp_route(None, c, "Notepad") is False         # no such tab: the desktop window
    assert server._cdp_route(None, c, 1234) is False              # an hwnd is always the desktop
    monkeypatch.setattr(server, "_get_cdp", lambda create=False: c if create else None)
    assert server._cdp_route(None, None, "Notepad") is False      # lazy CDP stays unloaded for plain desktop targets
    assert server._cdp_route(None, None, "tab:x") is True and calls[-1] == ("cdp.tab", ("x",))


def test_risky_names_include_publish():
    assert winhands.tree.risky("Publish") and winhands.tree.risky("Publicar") and not winhands.tree.risky("Save")


def test_a_sign_in_page_is_not_work_at_risk():
    pages = {"targetInfos": [
        {"type": "page", "targetId": "T1", "url": "https://login.microsoftonline.com/common/oauth2/authorize?x=1"},
        {"type": "page", "targetId": "T2", "url": "about:blank"}]}
    c, _ = _desk({"Target.getTargets": pages}, [])
    assert c._work_at_risk() == []                                # browser(show=True) for the first login: no guard
    pages["targetInfos"].append({"type": "page", "targetId": "T3", "url": "https://make.powerapps.com/e/x/studio"})
    assert [t["targetId"] for t in c._work_at_risk()] == ["T3"]


def test_stale_devtools_active_port_unlinks_and_caches_without_http_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(cdp, "HOME", tmp_path)
    monkeypatch.setattr(cdp, "find_exe", lambda kind: "C:/fake/brave.exe")
    monkeypatch.setattr(cdp, "_DEAD_PORTS", {})
    probes = []
    monkeypatch.setattr(cdp, "_http_ws_url", lambda port, timeout=0.5: probes.append(port) or None)

    ob = cdp.OwnBrowser("brave")
    ob.dir.mkdir()
    ob.port_file.write_text("9222\n/devtools/browser/dead", encoding="utf-8")

    # 1) Profile not in use: zero HTTP probes and dead DevToolsActivePort is unlinked immediately
    monkeypatch.setattr(cdp, "_profile_in_use", lambda d: False)
    assert ob.endpoint() is None
    assert probes == [] and not ob.port_file.exists()

    # 2) Profile in use with unresponsive port: probes once, then caches negative by (path, mtime_ns, size)
    ob.port_file.write_text("9223\n/devtools/browser/stuck", encoding="utf-8")
    monkeypatch.setattr(cdp, "_profile_in_use", lambda d: True)
    assert ob.endpoint() is None
    assert ob.endpoint() is None
    assert probes == [9223]

    # 3) File rewritten (new content/size): cache invalidates and live endpoint succeeds
    ob.port_file.write_text("9224\n/devtools/browser/alive-new", encoding="utf-8")
    monkeypatch.setattr(cdp, "_http_ws_url", lambda port, timeout=0.5: (
        probes.append(port), ("127.0.0.1", port, "/devtools/browser/alive-new"))[1])
    assert ob.endpoint() == ("127.0.0.1", 9224, "/devtools/browser/alive-new")
    assert probes == [9223, 9224]


def test_cdp_after_action_skips_duplicate_walk_after_observe(monkeypatch):
    sleeps = []
    monkeypatch.setattr(cdp.time, "sleep", sleeps.append)
    ax_calls = [0]

    def ax(p, s):
        ax_calls[0] += 1
        return {"nodes": [_ax("1", "RootWebArea", "App", ["2"], bid=1), _ax("2", "button", "Save", bid=2)]}

    c, _ = _desk({
        "Page.getFrameTree": {"frameTree": {"frame": {"id": "M"}}},
        "Accessibility.getFullAXTree": ax,
        "Target.getTargetInfo": {"targetInfo": {"title": "App", "url": "https://app.test"}},
    }, [])
    c.acted = True
    c.observe()
    assert ax_calls[0] == 1
    out = c.after_action()
    assert "(already observed in run)" in out and ax_calls[0] == 1 and sleeps == []

    # Subsequent action clears _fresh_obs so after_action runs diff again
    c.acted = True
    c.after_action()
    assert ax_calls[0] == 2 and sleeps == [cdp.SETTLE]


def test_cdp_point_skips_paint_wait_on_main_frame_with_unrelated_iframe():
    nodes = [_node(7, "button", "Save", sid="S1")]
    c, ids = _desk({
        "Accessibility.getPartialAXTree": _same_ax(nodes),
        "DOM.getContentQuads": _quad(100, 200, 180, 230),
        "Page.getLayoutMetrics": _metrics(0, 0),
        "DOM.getNodeForLocation": {"backendNodeId": 7},
    }, nodes)
    c.frames = {"AD1": {"target_id": "F_AD", "parent": "S1", "url": "https://ads.example", "ready": True}}
    c.click(ids[7])
    assert c.cli.mouse() == [(140, 215)]
    assert c.cli.sent("Runtime.evaluate") == []                    # no 2-rAF wait on main frame due to ad iframe


def test_cdp_click_allows_non_risky_roles_and_blocks_risky_buttons():
    nodes = [_node(7, "edit", "Select date to publish"), _node(8, "button", "Publish")]
    c, ids = _desk({
        "Accessibility.getPartialAXTree": _same_ax(nodes),
        "DOM.getContentQuads": _quad(100, 200, 180, 230),
        "Page.getLayoutMetrics": _metrics(0, 0),
        "DOM.getNodeForLocation": {"backendNodeId": 7},
    }, nodes)
    c.click(ids[7])                                                # edit role is non-risky
    assert c.cli.mouse() == [(140, 215)]
    with pytest.raises(winhands.common.GuardBlocked):
        c.click(ids[8])                                            # button "Publish" still blocked


def test_cdp_copy_reads_element_active_selection_and_monaco_fallback():
    nodes = [_node(8, "edit", "Formula", value="Set(x, 1)")]
    res = {"el": "If(x, 1, 2)", "eval": "selected text"}

    def fn(p, s):
        if "activeElement" in p["functionDeclaration"]:
            return {"result": {"value": 3}}
        return {"result": {"value": res["el"]}}

    c, ids = _desk({
        "Accessibility.getPartialAXTree": _same_ax(nodes),
        "DOM.resolveNode": {"object": {"objectId": "o"}},
        "Runtime.callFunctionOn": fn,
        "Runtime.evaluate": lambda p, s: {"result": {"value": res["eval"]}},
    }, nodes)
    assert c.copy(id=ids[8]) == "If(x, 1, 2)"
    assert c.copy() == "selected text"

    # Monaco hidden textarea returns "" from .value -> falls back to clipboard copy in invisible mode
    res["el"] = ""
    res["eval"] = "Full\nMonaco\nFormula"
    assert c.copy(id=ids[8]) == "Full\nMonaco\nFormula"
    assert ("rawKeyDown", "c") in _keys_sent(c)


def test_cdp_prunes_registry_on_tab_switch_and_close():
    nodes1 = [_node(7, "button", "Save")]
    c, ids1 = _desk({
        "Target.attachToTarget": lambda p, s: {"sessionId": f"S_{p['targetId']}"},
        "Target.getTargets": {"targetInfos": [
            {"type": "page", "targetId": "T1", "title": "One", "url": "https://a.test"},
            {"type": "page", "targetId": "T2", "title": "Two", "url": "https://b.test"},
        ]},
    }, nodes1)
    assert ids1[7] in c.reg.rec
    # Switching to T2 prunes T1's stale registry records
    c.attach({"targetId": "T2", "title": "Two", "url": "https://b.test"})
    assert ids1[7] not in c.reg.rec and "T1" not in c.flat
    # Closing T2 prunes T2's records too
    nodes2 = [_node(9, "button", "Run", sid="S_T2")]
    c.reg.assign("T2", nodes2)
    c.flat["T2"] = nodes2
    id2 = c.reg.id_of(nodes2[0])
    c.close_tab("T2")
    assert id2 not in c.reg.rec and "T2" not in c.flat and "T2" not in c.last


def test_copy_of_the_active_field_runs_the_function_it_defines():
    assert cdp._JS_COPY_ACTIVE.endswith(")()")      # a function that is never called reads as "{}"


def test_a_slow_answer_does_not_leave_our_running_browser_for_dead(tmp_path, monkeypatch):
    monkeypatch.setattr(cdp, "HOME", tmp_path)
    monkeypatch.setattr(cdp, "find_exe", lambda kind: "C:/fake/brave.exe")
    monkeypatch.setattr(cdp, "_DEAD_PORTS", {})
    monkeypatch.setattr(cdp, "_profile_in_use", lambda d: True)
    now, alive = [100.0], [False]
    monkeypatch.setattr(cdp.time, "monotonic", lambda: now[0])
    ws = ("127.0.0.1", 9222, "/devtools/browser/x")
    monkeypatch.setattr(cdp, "_http_ws_url", lambda port, timeout=0.5: ws if alive[0] else None)
    ob = cdp.OwnBrowser("brave")
    ob.dir.mkdir()
    ob.port_file.write_text("9222\n/devtools/browser/x", encoding="utf-8")
    assert ob.endpoint() is None
    alive[0] = True
    now[0] += 5
    assert ob.endpoint() == ws


def test_coming_back_to_a_tab_never_diffs_against_ids_already_forgotten():
    nodes = [_node(7, "button", "Save")]
    c, _ = _desk({}, nodes)
    c.last["T1"], c.last_url["T1"], c.goals["T1"] = c.reg.lines(nodes), "https://a.test", "https://goal.test"
    c._prune_tab("T1", still_open=True)
    assert "T1" not in c.last and "T1" not in c.last_url and c.goals["T1"] == "https://goal.test"


def test_observe_shows_and_finds_the_controls_inside_list_items():
    link = _node(4, "hyperlink", "Home")
    item = {**_node(3, "list item", "Home page"), "children": [link]}
    more = [{**_node(100 + i, "list item", f"Row {i}"), "children": [_node(200 + i, "button", f"Go {i}")]} for i in range(30)]
    tree = {**_node(1, "document", "Studio"), "children": [{**_node(2, "list", "Menu"), "children": [item, *more]}]}
    c, _ = _desk({}, [])
    c._act = lambda **kw: (c.cli, "S1")
    c._refresh_meta = lambda: None
    c._session_tree = lambda sid, budget: tree
    text = c.observe()["text"]                          # every page with a menu raised KeyError here
    assert 'hyperlink "Home"' in text and 'Go 29' not in text
    assert c.find(name="Home", role="hyperlink", raw=True) and c.find(name="Go 29", raw=True)
    assert "Go 29" not in "\n".join(c.last["T1"].values())


def test_launch_and_quit_ask_a_slow_browser_again(tmp_path, monkeypatch):
    monkeypatch.setattr(cdp, "HOME", tmp_path)
    monkeypatch.setattr(cdp, "find_exe", lambda kind: "C:/fake/brave.exe")
    monkeypatch.setattr(cdp, "_DEAD_PORTS", {})
    monkeypatch.setattr(cdp, "_profile_in_use", lambda d: True)
    monkeypatch.setattr(cdp.time, "sleep", lambda s: None)
    ws, answers = ("127.0.0.1", 9222, "/devtools/browser/x"), [None, None, True]
    monkeypatch.setattr(cdp, "_http_ws_url", lambda port, timeout=0.5: ws if answers.pop(0) else None)
    ob = cdp.OwnBrowser("brave")
    ob.dir.mkdir()
    ob.port_file.write_text("9222\n/devtools/browser/x", encoding="utf-8")
    assert ob.endpoint() is None
    assert ob.launch() == ws                            # slow twice, then it answers: never "opened by hand"
    ob_calls = []
    cdp._DEAD_PORTS[str(ob.port_file)] = ((ob.port_file.stat().st_mtime_ns, ob.port_file.stat().st_size), float("inf"))
    monkeypatch.setattr(ob, "endpoint", lambda cache_neg=True: ob_calls.append(cache_neg))
    assert ob.quit() is False and ob_calls == [False]

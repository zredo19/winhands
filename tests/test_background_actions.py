"""Pinned helpers never touch the physical desktop; native calls below are fakes."""
from types import SimpleNamespace

import pytest

from winhands import background_mode as mode, input_policy, inputs, uia, server
from winhands.background import BackgroundPaused, BackgroundProtocolError


def forbidden(*args, **kwargs):
    pytest.fail('Physical input, foreground access or UIA escaped quarantine')


@pytest.fixture
def pinned(monkeypatch):
    from winhands import background_actions as actions
    calls = []
    session = SimpleNamespace(identity=SimpleNamespace(target_hwnd='123', target_pid=456,
                              start_ticks='789', session='a' * 32), state='ACTIVE')
    session.request = lambda method, params=None: (calls.append((method, params)),
        {'virtualPosition': {'x': 20, 'y': 30}})[1]
    monkeypatch.setattr(mode, '_state', {**mode._state, 'sessions': {'123': session},
                         'current': '123', 'pins': {'123': 'generation'}, 'needs_observation': set()})
    monkeypatch.setattr(actions, '_validate', lambda s: None)
    monkeypatch.setattr(actions, '_vkey', lambda s, k: {'ctrl': 0xA2, 'a': 0x41, 'enter': 0x0D}[k])
    monkeypatch.setattr(inputs, '_u32', SimpleNamespace(SendInput=forbidden, GetCursorPos=forbidden,
                         GetForegroundWindow=forbidden, GetSystemMetrics=forbidden, VkKeyScanW=forbidden))
    monkeypatch.setattr(inputs, 'guard', forbidden)
    monkeypatch.setattr(inputs, 'on_move', forbidden)
    monkeypatch.setattr(inputs, 'on_click', forbidden)
    monkeypatch.setattr(inputs, 'check', None)
    monkeypatch.setattr(actions, '_held', {})
    input_policy._enter_background()
    yield session, calls, actions
    input_policy._enter_normal()


def test_saved_helpers_route_to_one_pinned_session(pinned):
    session, calls, _ = pinned
    move, click, press, text = inputs.move, inputs.click_at, inputs.press, inputs.text
    move(20, 30)
    click(20, 30, hold=0)
    press('ctrl+a', hold=0)
    text('before ñ 😀\nnext')
    assert calls[:4] == [('move', {'x': 20, 'y': 30}), ('move', {'x': 20, 'y': 30}),
                         ('button', {'button': 'left', 'action': 'down'}),
                         ('button', {'button': 'left', 'action': 'up'})]
    assert calls[4:8] == [('key', {'vkey': 0xA2, 'action': 'down'}),
                         ('key', {'vkey': 0x41, 'action': 'down'}),
                         ('key', {'vkey': 0x41, 'action': 'up'}),
                         ('key', {'vkey': 0xA2, 'action': 'up'})]
    assert ('text', {'text': 'before ñ 😀'}) in calls
    assert ('text', {'text': 'next'}) in calls
    assert inputs.cursor() == (20, 30)


def test_pause_during_held_combo_never_sends_late_up(pinned, monkeypatch):
    session, calls, actions = pinned
    monkeypatch.setattr(actions, '_wait', lambda s, t: (setattr(s, 'state', 'PAUSED'),
        (_ for _ in ()).throw(BackgroundPaused('paused')))[1])
    with pytest.raises(BackgroundPaused):
        inputs.press('ctrl+a')
    assert all(params['action'] == 'down' for method, params in calls)
    assert not actions._held.get(session.identity.session)


def test_failed_pause_never_sends_late_button_up(pinned, monkeypatch):
    session, calls, actions = pinned
    monkeypatch.setattr(actions, '_wait', lambda s, t: (setattr(s, 'state', 'PAUSE_FAILED'),
        (_ for _ in ()).throw(BackgroundPaused('failed')))[1])
    with pytest.raises(BackgroundPaused):
        inputs.click_at(20, 30)
    assert calls[-1] == ('button', {'button': 'left', 'action': 'down'})


@pytest.mark.parametrize('state', ['PAUSING', 'PAUSED', 'PAUSE_FAILED', 'RESUME_FAILED'])
def test_paused_helpers_and_cleanup_send_nothing(pinned, state):
    session, calls, _ = pinned
    session.state = state
    for action in (lambda: inputs.move(20, 30), lambda: inputs.text('no'), inputs.release_all):
        with pytest.raises((BackgroundPaused, BackgroundProtocolError)):
            action()
    assert calls == []


def test_resume_requires_real_observation_even_after_target_switch(pinned):
    _, calls, _ = pinned
    mode._state['needs_observation'].add('123')
    mode.input_target(123)
    with pytest.raises(input_policy.BackgroundBlockedError, match='observation'):
        inputs.move(20, 30)
    assert calls == [] and mode.input_status()['needsObservation']


def test_release_all_releases_only_own_virtual_inputs(pinned):
    _, calls, _ = pinned
    inputs.key_down('ctrl'); inputs.mouse_down('right')
    inputs.release_all()
    assert calls[-2:] == [('button', {'button': 'right', 'action': 'up'}),
                          ('key', {'vkey': 0xA2, 'action': 'up'})]


@pytest.mark.parametrize('action', [
    lambda: inputs.send(inputs.key_input(1)),
    lambda: inputs.type_keys('{WIN}r'),
    lambda: inputs.type_keys('{ALT}{TAB}'),
    lambda: inputs.type_keys('{CTRL}{ALT}{DELETE}'),
])
def test_unsupported_routes_stay_closed(pinned, action):
    with pytest.raises(input_policy.BackgroundBlockedError):
        action()
    assert pinned[1] == []


def test_desk_key_type_without_uia_selectors_use_pinned_route(pinned, monkeypatch):
    desk = object.__new__(uia.Desk)
    desk.confirmed = True
    desk.deny = []
    desk.stop = forbidden
    monkeypatch.setattr(desk, '_front', forbidden)
    monkeypatch.setattr(desk, 'resolve', forbidden)
    monkeypatch.setattr(uia, '_title', lambda hwnd: 'Owned probe')
    desk.key('ctrl+a')
    desk.type('ñ 😀')
    assert ('text', {'text': 'ñ 😀'}) in pinned[1]
    with pytest.raises(input_policy.BackgroundBlockedError):
        desk.type('no', id=1)


def test_generation_or_process_change_blocks_before_native_send(pinned, monkeypatch):
    _, calls, actions = pinned
    monkeypatch.setattr(actions, '_validate', lambda s: (_ for _ in ()).throw(
        BackgroundProtocolError('Target generation changed')))
    with pytest.raises(BackgroundProtocolError):
        inputs.move(20, 30)
    assert calls == []


def test_generation_marker_detects_reused_hwnd_and_removes_only_own_property(monkeypatch):
    properties = {}
    monkeypatch.setattr(mode, '_state', {**mode._state, 'pins': {}})
    monkeypatch.setattr(mode, '_user32', SimpleNamespace(
        SetPropW=lambda h, n, v: (properties.update({(h, n): v}), True)[1],
        GetPropW=lambda h, n: properties.get((h, n)),
        RemovePropW=lambda h, n: properties.pop((h, n), None)))
    mode._pin('123')
    name = mode._state['pins']['123']
    assert mode._check_pin('123')
    properties.clear()  # Windows destroys all properties with the old HWND
    assert not mode._check_pin('123')
    properties[(123, 'foreign')] = 9
    mode._unpin('123')
    assert properties == {(123, 'foreign'): 9}
    mode._state['pins']['123'] = name
    properties[(123, name)] = 2
    with pytest.raises(RuntimeError, match='cleanup unconfirmed'):
        mode._unpin('123')
    assert properties[(123, name)] == 2 and mode._state['pins']['123'] == name


def test_failed_generation_mark_is_retained_for_cleanup(monkeypatch):
    monkeypatch.setattr(mode, '_state', {**mode._state, 'pins': {}})
    monkeypatch.setattr(mode, '_user32', SimpleNamespace(SetPropW=lambda *a: False))
    with pytest.raises(OSError):
        mode._pin('123')
    assert mode._state['pins']['123'].startswith('WinHands.Background.')


def test_key_translation_uses_target_thread_layout_and_extended_scan(pinned, monkeypatch):
    session, _, actions = pinned
    # Restore the real translation function patched by the general fixture.
    import importlib
    real_vkey = importlib.reload(actions)._vkey
    seen = []
    def thread(hwnd, pid):
        pid._obj.value = 456
        return 77
    monkeypatch.setattr(actions, '_validate', lambda s: None)
    monkeypatch.setattr(actions, '_u32', SimpleNamespace(GetWindowThreadProcessId=thread,
        GetKeyboardLayout=lambda tid: (seen.append(('layout', tid)), 88)[1],
        MapVirtualKeyExW=lambda scan, kind, layout: (seen.append((scan, kind, layout)), 0xA3)[1]))
    assert real_vkey(session, 'rctrl') == 0xA3
    assert seen == [('layout', 77), (0xE01D, 3, 88)]
    actions._u32.MapVirtualKeyExW = lambda *a: 0
    with pytest.raises(ValueError, match='not translatable'):
        real_vkey(session, 'rctrl')


def test_activation_rejects_outstanding_physical_holds_before_any_quarantine(monkeypatch):
    monkeypatch.setattr(inputs, 'held', {('key', 0x1D)})
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\host.exe')
    monkeypatch.setattr(mode, 'NativeHost', forbidden)
    with pytest.raises(RuntimeError, match='physical'):
        mode.input_mode('background', targets=[123])
    assert input_policy.is_normal() and inputs.held == {('key', 0x1D)}


def test_run_emergency_closes_background_lease_and_stays_disarmed(pinned, monkeypatch):
    _, _, _ = pinned
    events = []
    desk = SimpleNamespace(mark=forbidden, after_action=forbidden, route_note=forbidden, confirmed=False)
    monkeypatch.setattr(server, 'state', {**server.state, 'desk': desk, 'overlay': None,
                         'ns': {'press': inputs.press, 'Killed': server.Killed}, 'skills_loaded': []})
    monkeypatch.setattr(server.HOOKS, 'start', lambda: None)
    monkeypatch.setattr(server.HOOKS, 'stop', lambda: None)
    monkeypatch.setattr(mode, 'input_close', lambda: (events.append('closed'), input_policy._disarm()))
    result = server._exec("press('ctrl+a', hold=0); raise Killed('own emergency')", False)
    assert events == ['closed'] and 'own emergency' in result[0]
    assert not input_policy.is_normal()


@pytest.mark.parametrize('action', [lambda: inputs.move(float('nan'), 2), lambda: inputs.move(40000, 2),
    lambda: inputs.click_at(20, 30, count=0), lambda: inputs.press('a', times=True),
    lambda: inputs.text('\ud800'), lambda: inputs.wheel(101), lambda: inputs.mouse_down('other'),
    lambda: inputs.drag([(20, 30)], duration=.1)])
def test_bad_input_rejected_before_any_native_send(pinned, action):
    with pytest.raises((ValueError, UnicodeError)):
        action()
    assert pinned[1] == []


def test_background_key_and_type_keep_deny_and_chat_guards_on_fixed_target(pinned, monkeypatch):
    desk = object.__new__(uia.Desk)
    desk.confirmed, desk.deny = False, ['bank']
    monkeypatch.setattr(uia, '_title', lambda h: 'Bank own fixture')
    with pytest.raises(PermissionError):
        desk.type('no')
    desk.deny = []
    monkeypatch.setattr(uia, '_title', lambda h: 'Discord fixture')
    monkeypatch.setattr(uia, '_exe', lambda p: 'fixture.exe')
    with pytest.raises(uia.GuardBlocked):
        desk.key('enter')
    with pytest.raises(uia.GuardBlocked):
        desk.type('no', enter=True)
    assert pinned[1] == []


def test_target_switch_cannot_strand_held_virtual_keys(pinned):
    inputs.key_down('ctrl')
    mode._state['sessions']['456'] = pinned[0]
    with pytest.raises(RuntimeError, match='held'):
        mode.input_target(456)
    assert mode.input_status()['target'] == '123'


def test_normal_overlay_hide_is_verified_before_activation(monkeypatch):
    visible, calls = {44}, []
    overlay = SimpleNamespace(windows={44}, hide=lambda delay: calls.append(delay))
    monkeypatch.setattr(server, 'state', {**server.state, 'overlay': overlay})
    monkeypatch.setattr(mode, '_user32', SimpleNamespace(IsWindowVisible=lambda h: h in visible))
    monkeypatch.setattr(mode.time, 'sleep', lambda _: visible.clear())
    mode._hide_normal_overlay()
    assert calls == [0] and not visible


def test_pinned_uia_actions_use_virtual_route_and_reject_setfocus_or_foreign_hwnd(pinned, monkeypatch):
    _, calls, _ = pinned
    desk = object.__new__(uia.Desk)
    desk.reg = uia.Registry()
    desk.flat, desk.last, desk.canvas, desk.deny, desk.confirmed = {}, {}, {}, [], True
    desk.stop = lambda: None
    monkeypatch.setattr(desk, '_front', forbidden)
    monkeypatch.setattr(uia, '_title', lambda h: 'Owned probe')
    node = {'rid': (1,), 'role': 'edit', 'name': 'Cell', 'value': '', 'rect': (10, 20, 30, 40),
            'focused': False, 'enabled': True, 'settable': False, 'invoke': False, 'el': object(), 'children': []}
    desk.reg.assign(123, [node])
    monkeypatch.setattr(desk, '_live', lambda rec: {'role': rec['role'], 'name': rec['name'], 'rect': rec['rect']})
    desk.click(id=1)
    desk.type('ok', id=1)
    desk.scroll(id=1, dir='down', n=2)
    assert ('move', {'x': 20, 'y': 30}) in calls
    assert ('text', {'text': 'ok'}) in calls
    assert ('scroll', {'delta': -240, 'horizontal': False}) in calls
    with pytest.raises(input_policy.BackgroundBlockedError):
        desk.action(id=1, what='focus')
    desk.reg.rec[1]['hwnd'] = 999
    with pytest.raises(input_policy.BackgroundBlockedError):
        desk.click(id=1)


def test_move_rel_routes_relative_to_virtual_cursor(pinned):
    _, calls, _ = pinned
    inputs.move_rel(10, -6, steps=2, duration=0)
    assert calls == [
        ('input_status', None),
        ('move', {'x': 25, 'y': 27}),
        ('move', {'x': 30, 'y': 24}),
    ]


def test_move_rel_requires_known_virtual_cursor(pinned):
    session, calls, _ = pinned
    recorded = []
    session.request = lambda method, params=None: (recorded.append((method, params)), {'virtualPosition': None})[1]
    with pytest.raises(BackgroundProtocolError, match='Virtual cursor position unknown'):
        inputs.move_rel(5, 5)
    assert recorded == [('input_status', None)] and calls == []


def test_type_keys_routes_text_tags_and_chords(pinned, monkeypatch):
    _, calls, actions = pinned
    keymap = {'ctrl': 0xA2, 'shift': 0xA0, 'enter': 0x0D, 'tab': 0x09, 'c': 0x43, 'a': 0x41}
    monkeypatch.setattr(actions, '_vkey', lambda s, k: keymap[k])
    inputs.type_keys('hi\n{TAB}{CTRL}c{SHIFT}A', gap=0)
    assert calls == [
        ('text', {'text': 'hi'}),
        ('key', {'vkey': 0x0D, 'action': 'down'}),
        ('key', {'vkey': 0x0D, 'action': 'up'}),
        ('key', {'vkey': 0x09, 'action': 'down'}),
        ('key', {'vkey': 0x09, 'action': 'up'}),
        ('key', {'vkey': 0xA2, 'action': 'down'}),
        ('key', {'vkey': 0x43, 'action': 'down'}),
        ('key', {'vkey': 0x43, 'action': 'up'}),
        ('key', {'vkey': 0xA2, 'action': 'up'}),
        ('key', {'vkey': 0xA0, 'action': 'down'}),
        ('key', {'vkey': 0x41, 'action': 'down'}),
        ('key', {'vkey': 0x41, 'action': 'up'}),
        ('key', {'vkey': 0xA0, 'action': 'up'}),
    ]


@pytest.mark.parametrize('bad', ['{UNCLOSED', '{UNKNOWN}', '{CTRL}', 'bad\x00nul', 'lone\ud83d', 'lone\ude00'])
def test_type_keys_rejects_malformed_or_lone_surrogate_before_dispatch(pinned, bad):
    _, calls, _ = pinned
    with pytest.raises(ValueError):
        inputs.type_keys(bad, gap=0)
    assert calls == []


def test_surrogate_pair_emojis_stay_intact_across_text_and_type_keys(pinned):
    _, calls, _ = pinned
    samples = ['PRE_A1 😀_1', 'PRE_A1 🚀_2', 'PRE_A1 🎉_3']
    for item in samples:
        inputs.text(item)
        inputs.type_keys(item, gap=0)
    assert calls == [('text', {'text': item}) for item in samples for _ in (0, 1)]


def test_extended_navigation_keys_and_arrow_aliases_send_extended_flag(pinned, monkeypatch):
    _, calls, actions = pinned
    vkmap = {'arrowdown': 0x28, 'down': 0x28, 'arrowup': 0x26, 'del': 0x2E, 'home': 0x24, 'enter': 0x0D}
    monkeypatch.setattr(actions, '_vkey', lambda s, k: vkmap[k.lower()])
    inputs.press('arrowdown', hold=0)
    inputs.press('del', hold=0)
    inputs.press('enter', hold=0)
    assert calls == [
        ('key', {'vkey': 0x28, 'action': 'down', 'extended': True}),
        ('key', {'vkey': 0x28, 'action': 'up', 'extended': True}),
        ('key', {'vkey': 0x2E, 'action': 'down', 'extended': True}),
        ('key', {'vkey': 0x2E, 'action': 'up', 'extended': True}),
        ('key', {'vkey': 0x0D, 'action': 'down'}),
        ('key', {'vkey': 0x0D, 'action': 'up'}),
    ]


def test_empty_bounding_rect_rejected_in_background_click_type_and_scroll(pinned, monkeypatch):
    _, calls, _ = pinned
    desk = object.__new__(uia.Desk)
    desk.reg = uia.Registry()
    desk.flat, desk.last, desk.canvas, desk.deny, desk.confirmed = {}, {}, {}, [], True
    desk.stop = lambda: None
    monkeypatch.setattr(uia, '_title', lambda h: 'Brave Studio')
    node = {'rid': (1,), 'role': 'edit', 'name': 'Unpainted', 'value': '', 'rect': (0, 0, 0, 0),
            'focused': False, 'enabled': True, 'settable': False, 'invoke': False, 'el': object(), 'children': []}
    desk.reg.assign(123, [node])
    monkeypatch.setattr(desk, '_live', lambda rec: {'role': rec['role'], 'name': rec['name'], 'rect': rec['rect']})
    for op in (lambda: desk.click(id=1), lambda: desk.type('abc', id=1), lambda: desk.scroll(id=1)):
        with pytest.raises(uia.StaleTarget, match='empty bounding rectangle'):
            op()
    assert calls == []

"""No real input, focus changes, capture or overlay is permitted in these tests."""
import sys
from types import SimpleNamespace

import pytest

from winhands import input_policy as policy, inputs, uia, vision, server


@pytest.fixture(autouse=True)
def normal_policy():
    policy._unlock_for_tests()
    policy._enter_normal()
    yield
    policy._unlock_for_tests()
    policy._enter_normal()


def forbidden(*args, **kwargs):
    pytest.fail('Legacy desktop side effect or foreign read escaped quarantine')


def test_background_and_disarmed_require_explicit_normal():
    policy.require_normal('input')
    for transition in (policy._enter_background, policy._disarm):
        transition()
        assert not policy.is_normal()
        with pytest.raises(policy.BackgroundBlockedError, match='input'):
            policy.require_normal('input')
        assert not policy.is_normal()
    policy._enter_normal()
    policy.require_normal('input')


@pytest.mark.parametrize('transition', [policy._enter_background, policy._disarm])
def test_saved_input_aliases_and_final_raw_barrier(transition, monkeypatch):
    aliases = [inputs.touch, inputs._raw, inputs.release_all, inputs.cursor, inputs._cursor, inputs._foreground,
               lambda: inputs.move(1, 2), lambda: inputs.type_keys('a'), lambda: inputs.text('a'), lambda: inputs.press('a')]
    monkeypatch.setattr(inputs, '_u32', SimpleNamespace(SendInput=forbidden, GetCursorPos=forbidden, GetForegroundWindow=forbidden, GetSystemMetrics=forbidden, VkKeyScanW=forbidden))
    monkeypatch.setattr(inputs, 'guard', forbidden)
    monkeypatch.setattr(inputs, 'held', {('key', 1)})
    transition()
    for alias in aliases:
        with pytest.raises(policy.BackgroundBlockedError):
            alias()
    assert inputs.held == {('key', 1)}


def test_final_raw_barrier_does_not_depend_on_touch_guard(monkeypatch):
    monkeypatch.setattr(inputs, 'touch', lambda: None)
    monkeypatch.setattr(inputs, '_u32', SimpleNamespace(SendInput=forbidden))
    policy._enter_background()
    with pytest.raises(policy.BackgroundBlockedError, match='SendInput'):
        inputs.send(inputs.key_input(1))


@pytest.mark.parametrize('name,args,kwargs', [
    ('resolve', (), {}), ('resolve', (123,), {}), ('after_action', (), {}), ('_front', (object(),), {}),
    ('click', (), {'id': 1}), ('set_value', (), {'id': 1, 'value': 'text'}), ('action', (), {'id': 1, 'what': 'focus'}),
    ('type', ('text',), {'id': 1}), ('key', ('enter',), {}), ('scroll', (), {'id': 1}), ('focus', (), {'hwnd': 123}),
    ('app', ('unused.exe',), {}), ('wait_window', (), {}), ('sh', ('unused',), {}),
])
def test_desk_aliases_block_before_resolve_patterns_focus_or_launch(name, args, kwargs, monkeypatch):
    desk = object.__new__(uia.Desk)
    desk.auto = SimpleNamespace(ControlFromHandle=forbidden, GetForegroundControl=forbidden)
    desk.stop = forbidden
    alias = getattr(desk, name)
    monkeypatch.setattr(uia, '_u32', SimpleNamespace(GetForegroundWindow=forbidden, ShowWindow=forbidden, SetForegroundWindow=forbidden))
    policy._enter_background()
    with pytest.raises(policy.BackgroundBlockedError):
        alias(*args, **kwargs)


def test_windows_allowed_in_background_and_blocked_in_disarmed(monkeypatch):
    desk = object.__new__(uia.Desk)
    monkeypatch.setattr(uia, '_top_hwnds', lambda: [])
    policy._enter_background()
    assert desk.windows() == ''
    policy._disarm()
    with pytest.raises(policy.BackgroundBlockedError):
        desk.windows()


def test_lock_background_only_never_returns_to_normal_until_unlocked():
    assert policy.is_background_only() is False
    policy.lock_background_only()
    assert policy.is_background_only() is True
    assert policy._mode == 'background' and not policy.is_normal()
    policy._enter_normal()
    assert policy._mode == 'background' and not policy.is_normal()
    policy._disarm()
    assert policy._mode == 'disarmed'
    policy._enter_normal()
    assert policy._mode == 'background'
    with pytest.raises(policy.BackgroundBlockedError):
        policy.require_normal('input')
    policy._unlock_for_tests()
    assert policy.is_background_only() is False
    policy._enter_normal()
    assert policy.is_normal() and policy._mode == 'normal'


@pytest.mark.parametrize('capture', [lambda: vision._sct(), lambda: vision.desktop(), lambda: vision._screen(),
                                  lambda: vision.grab_img((1, 2, 3, 4)), lambda: vision.grab_window(123),
                                  lambda: vision.capture(), lambda: vision.capture(hwnd=123)])
def test_capture_aliases_never_read_desktop_or_unpinned_windows(capture, monkeypatch):
    monkeypatch.setattr(vision, '_u32', SimpleNamespace(GetWindowRect=forbidden))
    monkeypatch.setattr(vision, 'cover', forbidden)
    policy._enter_background()
    with pytest.raises(policy.BackgroundBlockedError):
        capture()


def test_background_ignores_human_activity_but_preserves_emergency_stop(monkeypatch):
    monkeypatch.setattr(server, 'state', {**server.state, 'killed': False, 'user': True, 'acting': True})
    monkeypatch.setattr(server, '_interrupt', forbidden)
    monkeypatch.setattr(inputs, 'busy', forbidden)
    policy._enter_background()
    server._check(); server._guard(); server._user_input('human playing')
    assert server.state['user'] is True
    server.state['killed'] = True
    with pytest.raises(server.Killed):
        server._check()


def test_background_exception_cleanup_never_releases_physical_input_or_retargets(monkeypatch):
    desk = SimpleNamespace(mark=forbidden, after_action=forbidden, route_note=forbidden, confirmed=False)
    ov = SimpleNamespace(show=forbidden, hide=forbidden, set_state=forbidden, set_provider=forbidden)
    monkeypatch.setattr(server, 'state', {**server.state, 'desk': desk, 'overlay': ov, 'ns': {}, 'skills_loaded': []})
    monkeypatch.setattr(server.HOOKS, 'start', lambda: None)
    monkeypatch.setattr(server.HOOKS, 'stop', lambda: None)
    monkeypatch.setattr(inputs, 'release_all', forbidden)
    policy._enter_background()
    result = server._exec("raise ValueError('own failure')", False)
    assert 'own failure' in result[0]
    assert not server.state['acting']
    assert not policy.is_normal()
    server._overlay_state(ov, 'thinking'); server._overlay_end(ov, False, False); server._overlay_on(desk)
    server._tint(object())


def test_background_namespace_show_and_observe_have_no_read_path(monkeypatch):
    monkeypatch.setattr(server.memory, 'load_skills', lambda ns: [])
    desk = object.__new__(uia.Desk)
    ns = server._namespace(desk)
    monkeypatch.setattr(vision, 'make_shot', forbidden)
    policy._disarm()
    with pytest.raises(policy.BackgroundBlockedError):
        ns['show'](region=(1, 2, 3, 4))
    with pytest.raises(policy.BackgroundBlockedError):
        server._observe(None, 'windows', None, False, False, 4, .25, 1280)


def test_background_main_never_constructs_normal_overlay(monkeypatch):
    monkeypatch.setitem(sys.modules, 'winhands.overlay', SimpleNamespace(Overlay=forbidden))
    monkeypatch.setattr(server.mcp, 'run', lambda: None)
    policy._enter_background()
    server.main()


def test_saved_overlay_callbacks_check_current_policy(monkeypatch):
    calls = []
    ov = SimpleNamespace(ready=SimpleNamespace(wait=lambda timeout: True), hwnd=1, windows=set(),
                         point=lambda *args: calls.append(('point', args)), click=lambda: calls.append(('click',)))
    monkeypatch.setitem(sys.modules, 'winhands.overlay', SimpleNamespace(Overlay=lambda: ov))
    monkeypatch.setenv('WINHANDS_OVERLAY', '1')
    monkeypatch.setattr(server.mcp, 'run', lambda: None)
    monkeypatch.setattr(server.EXEC, 'submit', lambda fn: None)
    monkeypatch.setattr(server, 'state', {**server.state, 'overlay': None})
    monkeypatch.setattr(inputs, 'on_move', None); monkeypatch.setattr(inputs, 'on_click', None)
    monkeypatch.setenv('WINHANDS_FOREGROUND', '1')  # the real-input mode under test; background is the default
    server.main()
    move, click = inputs.on_move, inputs.on_click
    move(1, 2); click('left')
    assert calls == [('point', (1, 2)), ('click',)]
    policy._disarm()
    move(3, 4); click('left')
    assert calls == [('point', (1, 2)), ('click',)]

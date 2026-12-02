"""Public background lifecycle: fake native host process, real hotkey message loop, never real input."""
import ctypes
import os
import subprocess
import sys
import time

import pytest

from test_background import PAUSE_HOST
from winhands import background_mode, input_policy
from winhands.background import _JsonLineProcess
from winhands.pause_hotkey import MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, HotkeyConflict, PauseHotkey

post = ctypes.WinDLL('user32').PostThreadMessageW
UNLIKELY = MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_WIN


@pytest.fixture
def lab(tmp_path, monkeypatch):
    script = tmp_path / 'pause_host.py'
    script.write_text(PAUSE_HOST, encoding='utf8')
    hosts = []

    def host(path, *, timeout=5):
        hosts.append(path)
        return _JsonLineProcess([sys.executable, str(script), 'ok'], timeout=timeout)

    monkeypatch.setattr(background_mode, 'NativeHost', host)
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (456, '789'))
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: None)
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: True)
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb: PauseHotkey(cb, vk=0x87, modifiers=UNLIKELY))
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\BackgroundMouse.exe')
    yield hosts
    background_mode.input_mode('normal')
    assert input_policy.is_normal()


def press_hotkey(expected):
    hotkey = background_mode._state['hotkey']
    assert post(hotkey.thread_id, 0x0312, hotkey.id, 0)
    for _ in range(300):
        if background_mode.input_status()['state'] == expected:
            return
        time.sleep(.01)
    raise AssertionError(f'hotkey did not reach {expected}')


def test_background_lifecycle_pause_resume_hotkey_and_close(lab):
    status = background_mode.input_mode('background', targets=[123])
    assert lab == [r'C:\lab\BackgroundMouse.exe']
    assert status['mode'] == 'background' and status['target'] == '123' and status['state'] == 'ACTIVE'
    assert status['pauseHotkey'] == 'Ctrl+P' and status['hotkeyKeyUpReachesForeground'] is True
    with pytest.raises(input_policy.BackgroundBlockedError):
        input_policy.require_normal('legacy click')
    paused = background_mode.input_pause(True)
    assert paused['state'] == 'PAUSED' and paused['acks']['123']['paused'] is True
    resumed = background_mode.input_pause(False)
    assert resumed['state'] == 'ACTIVE' and resumed['observeBeforeActing'] is True
    press_hotkey('PAUSED')
    press_hotkey('ACTIVE')
    closed = background_mode.input_close()
    assert closed['mode'] == 'disarmed' and not input_policy.is_normal(), 'closing never returns to normal by itself'
    assert background_mode._state['hotkey'] is None and background_mode.input_status()['targets'] == []
    assert background_mode.input_mode('normal')['mode'] == 'normal' and input_policy.is_normal()


def test_failed_activation_cleans_up_and_stays_disarmed(lab, monkeypatch):
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (999, '789'))  # host reports another PID
    with pytest.raises(Exception):
        background_mode.input_mode('background', targets=[123])
    status = background_mode.input_status()
    assert status['mode'] == 'disarmed' and status['targets'] == [] and status['lastProblem']
    assert background_mode._state['hotkey'] is None and background_mode._state['host'] is None


def test_hotkey_conflict_is_declared_before_the_host_starts(lab, monkeypatch):
    monkeypatch.setattr(background_mode, '_start_fallback_hotkey', lambda: None)  # every fallback taken too
    holder = PauseHotkey(lambda: None, vk=0x87, modifiers=UNLIKELY)
    holder.start()
    try:
        with pytest.raises(HotkeyConflict):
            background_mode.input_mode('background', targets=[123])
    finally:
        holder.stop()
    assert lab == [] and background_mode.input_status()['mode'] == 'disarmed'


def test_taken_ctrl_p_falls_back_to_a_free_pause_hotkey(lab, monkeypatch):
    """Another winhands (another AI client) holding Ctrl+P must not stop this one from working."""
    holder = PauseHotkey(lambda: None, vk=0x87, modifiers=UNLIKELY)
    holder.start()
    monkeypatch.setattr(background_mode, 'PAUSE_FALLBACKS', ('Ctrl+Alt+Shift+F11',))
    monkeypatch.setattr(background_mode, 'PauseHotkey',
                        lambda cb, vk=0x87, modifiers=UNLIKELY: PauseHotkey(cb, vk=vk, modifiers=modifiers))
    try:
        status = background_mode.input_mode('background', targets=[123])
    finally:
        holder.stop()
    assert status['state'] == 'ACTIVE' and status['pauseHotkey'] == 'Ctrl+Alt+Shift+F11'
    background_mode.input_close()


@pytest.mark.parametrize('targets, env', [([], True), (['abc'], True), ([123, 123], True), ('123', True)])
def test_bad_requests_change_nothing(lab, monkeypatch, targets, env):
    if not env:
        monkeypatch.delenv('WINHANDS_NATIVE_HOST')
    with pytest.raises(ValueError):
        background_mode.input_mode('background', targets=targets)
    assert lab == [] and input_policy.is_normal()


def test_without_native_host_targets_take_the_posted_route(lab, monkeypatch):
    monkeypatch.delenv('WINHANDS_NATIVE_HOST')
    status = background_mode.input_mode('background', targets=[123])
    assert lab == [] and status['state'] == 'ACTIVE' and status['route'] == 'posted'
    assert background_mode._state['sessions']['123'].reason == 'native host unavailable'
    background_mode.input_close()
    background_mode._state['posted_pids'].clear()


def test_second_activation_and_unknown_target_leave_the_session_untouched(lab):
    background_mode.input_mode('background', targets=[123])
    with pytest.raises(RuntimeError):
        background_mode.input_mode('background', targets=[123])
    with pytest.raises(ValueError):
        background_mode.input_target(456)
    with pytest.raises(ValueError):
        background_mode.input_mode('turbo')
    status = background_mode.input_status()
    assert status['mode'] == 'background' and status['state'] == 'ACTIVE' and len(lab) == 1
    assert background_mode.input_target(123)['target'] == '123'


def test_identify_matches_the_native_host_start_ticks():
    u = ctypes.WinDLL('user32')
    hwnd = u.GetShellWindow()
    if not hwnd:
        import threading
        out = []
        t = threading.Thread(target=lambda: (u.SetThreadDesktop(u.OpenDesktopW('Default', 0, False, 0x01FF)),
                                             out.append(u.GetShellWindow())))
        t.start(); t.join()
        hwnd = out[0]
    pid, ticks = background_mode.identify(hwnd)
    expected = subprocess.check_output(['powershell', '-NoProfile', '-Command',
        f'(Get-Process -Id {pid}).StartTime.ToUniversalTime().Ticks.ToString()'], text=True, timeout=20).strip()
    assert ticks == expected
    with pytest.raises(ValueError):
        background_mode.identify(0)


def test_run_namespace_exposes_the_background_helpers():
    from winhands import server, uia
    ns = server._namespace(object.__new__(uia.Desk))
    assert all(ns[name] is getattr(background_mode, name) for name in background_mode.HELPERS)


class Killed(BaseException):
    """Stands in for server.Killed, the emergency stop raised asynchronously in the run thread."""


def test_emergency_stop_during_close_still_finishes_cleanup(lab, monkeypatch):
    background_mode.input_mode('background', targets=[123])
    host, hotkey = background_mode._state['host'], background_mode._state['hotkey']
    session = background_mode._state['sessions']['123']
    monkeypatch.setattr(session, 'close', lambda: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        background_mode.input_close()
    assert not hotkey.thread_alive and host._child.poll() is not None, 'hotkey released and own host gone'
    status = background_mode.input_status()
    assert status['mode'] == 'disarmed' and status['targets'] == [] and 'Killed' in status['lastProblem']


def test_normal_requires_the_own_host_to_be_gone(lab, monkeypatch):
    background_mode.input_mode('background', targets=[123])
    host = background_mode._state['host']
    monkeypatch.setattr(host, 'close', lambda: None)  # cleanup that leaves the process running
    with pytest.raises(RuntimeError):
        background_mode.input_mode('normal')
    assert not input_policy.is_normal() and background_mode.input_status()['lastProblem']
    host._stop_child()
    assert background_mode.input_mode('normal')['mode'] == 'normal'


def test_the_ai_cannot_resume_a_pause_the_user_made(lab):
    background_mode.input_mode('background', targets=[123])
    press_hotkey('PAUSED')
    assert background_mode.input_status()['pausedBy'] == 'user'
    with pytest.raises(PermissionError):
        background_mode.input_pause(False)
    assert background_mode.input_status()['state'] == 'PAUSED'
    press_hotkey('ACTIVE')
    background_mode.input_pause(True)
    assert background_mode.input_status()['pausedBy'] == 'ai'
    assert background_mode.input_pause(False)['state'] == 'ACTIVE'


def test_hotkey_stays_reserved_until_every_lease_is_closed(lab, monkeypatch):
    background_mode.input_mode('background', targets=[123])
    hotkey, session = background_mode._state['hotkey'], background_mode._state['sessions']['123']
    real, seen = session.close, []
    monkeypatch.setattr(session, 'close', lambda: (seen.append(hotkey.thread_alive), real())[1])
    background_mode.input_close()
    assert seen == [True]


def test_set_provider_syncs_overlay_and_survives_legacy_hosts(lab, monkeypatch):
    from types import SimpleNamespace
    from winhands import overlay
    from winhands.background import BackgroundRemoteError
    events = []
    fake_ov = SimpleNamespace(
        set_provider=lambda p: events.append(('overlay_provider', p)),
        hide=lambda: events.append(('overlay_hide', None)),
    )
    monkeypatch.setattr(overlay, 'window_overlay', lambda: fake_ov, raising=False)
    monkeypatch.setitem(background_mode._state, 'provider', 'claude')
    try:
        status = background_mode.input_mode('background', targets=[123])
        assert status['provider'] == 'claude'
        assert ('overlay_provider', 'claude') in events
        session = background_mode._state['sessions']['123']
        monkeypatch.setattr(session, 'cursor_theme', lambda p: (_ for _ in ()).throw(BackgroundRemoteError('native_error', 'Unknown method cursor_theme')))
        try:
            # cursor_theme handles unsupported methods cleanly inside NativeSession, and set_provider also stays safe
            updated = background_mode.set_provider('codex')
        finally:
            pass
        assert updated['provider'] == 'codex' and session.state == 'ACTIVE' and not session._failed
        assert ('overlay_provider', 'codex') in events
        with pytest.raises(ValueError):
            background_mode.set_provider('')
    finally:
        monkeypatch.setitem(background_mode._state, 'provider', 'claude')


def test_input_status_telemetry_and_physical_isolation(lab, monkeypatch):
    baseline = background_mode.input_status()
    assert baseline['physicalIsolation'] == 'inactive'
    assert baseline['cursorVisible'] is False and baseline['virtualPosition'] is None

    active = background_mode.input_mode('background', targets=[123])
    assert active['physicalIsolation'] == 'pending-native-sync'
    assert active['cursorVisible'] is False and active['virtualPosition'] is None

    session = background_mode._state['sessions']['123']
    monkeypatch.setattr(session, 'peek_status', lambda: {
        'active': True, 'rawPhysicalFilter': {'enabled': False, 'filterDisabled': True, 'subclassInstalled': False},
    })
    assert background_mode.input_status()['physicalIsolation'] == 'disabled'

    monkeypatch.setattr(session, 'peek_status', lambda: {
        'active': True,
        'rawPhysicalFilter': {'enabled': True, 'subclassInstalled': True, 'physicalFilter': 'partial', 'faulted': False},
        'cursorVisible': True, 'virtualPosition': {'x': 11, 'y': 22},
    })
    live = background_mode.input_status()
    assert live['physicalIsolation'] == 'partial'
    assert live['cursorVisible'] is True and live['virtualPosition'] == {'x': 11, 'y': 22}

    monkeypatch.setattr(session, 'peek_status', lambda: {
        'active': True, 'rawPhysicalFilter': {'enabled': True, 'subclassInstalled': True, 'faulted': True},
    })
    assert background_mode.input_status()['physicalIsolation'] == 'faulted'

    paused = background_mode.input_pause(True)
    assert paused['physicalIsolation'] == 'disabled'
    assert paused['cursorVisible'] is False and paused['virtualPosition'] is None


def test_window_overlay_hides_on_pause_pause_failed_and_close(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from winhands import overlay
    from winhands.background import BackgroundPauseFailed
    hide_calls = []
    fake_ov = SimpleNamespace(set_provider=lambda p: None, hide=lambda: hide_calls.append('hide'))
    monkeypatch.setattr(overlay, 'window_overlay', lambda: fake_ov, raising=False)
    script = tmp_path / 'pause_host.py'
    script.write_text(PAUSE_HOST, encoding='utf8')
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (456, '789'))
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: None)
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: True)
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb: PauseHotkey(cb, vk=0x87, modifiers=UNLIKELY))
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\BackgroundMouse.exe')

    # Confirmed pause + close hide the overlay
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), 'ok'], timeout=timeout))
    try:
        background_mode.input_mode('background', targets=[123])
        background_mode.input_pause(True)
        assert len(hide_calls) == 1
        background_mode.input_close()
        assert len(hide_calls) == 2
    finally:
        background_mode.input_mode('normal')
    assert len(hide_calls) == 3

    # PAUSE_FAILED still hides the overlay before raising BackgroundPauseFailed
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), 'pause_hang'], timeout=timeout))
    try:
        background_mode.input_mode('background', targets=[123])
        with pytest.raises(BackgroundPauseFailed):
            background_mode._pause_all()
        assert len(hide_calls) == 4
    finally:
        background_mode.input_mode('normal')
        assert len(hide_calls) == 5


STAGE_B_LIFECYCLE_HOST = r'''
import json, sys
mode = sys.argv[1]
LEASE = 'a' * 32
active_rf = {'mode': 'disabled', 'active': False, 'supported': True, 'physicalFilter': 'disabled',
             'enabled': False, 'filterDisabled': True, 'subclassInstalled': False, 'faulted': False}
REFUSED = 'Target attachment rejected input or focus/raw delivery failed; outcome unknown; no automatic retry'
arms = 0
for line in sys.stdin:
    req = json.loads(line)
    ident, method, params = req['id'], req['method'], req.get('params', {})
    if method == 'status':
        result = {'backend': 'standalone-win32-messages', 'vendorRequired': False}
    elif method == 'open':
        result = {'session': LEASE, 'targetHwnd': '123', 'targetPid': 456,
                  'targetProcessStartUtcTicks': '789', 'target': {'hwnd': '123', 'pid': 456}}
    elif method == 'attach':
        result = {'active': True, 'scope': 'target-process', 'rawPhysicalFilter': dict(active_rf)}
    elif method == 'raw_filter':
        if mode == 'unsupported' and params.get('enabled'):
            sys.stdout.write(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'Physical isolation incompatible (directinput-unsupported); no silent shared fallback'}}) + '\n')
            sys.stdout.flush()
            continue
        arms += bool(params.get('enabled'))
        if params.get('enabled') and (mode == 'refused' or mode == 'refused_after_resume' and arms > 1):
            sys.stdout.write(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': REFUSED}}) + '\n')
            sys.stdout.flush()
            continue
        en = bool(params.get('enabled'))
        active_rf = {'mode': 'exclusive-physical-isolation' if en else 'disabled', 'active': en,
                     'supported': True, 'physicalFilter': 'active' if en else 'disabled',
                     'profile': params.get('profile'), 'enabled': en, 'filterDisabled': not en,
                     'subclassInstalled': en, 'faulted': False}
        result = dict(active_rf)
    elif method == 'cursor_theme':
        result = {'ok': True, 'provider': params.get('provider')}
    elif method == 'input_status':
        result = {'active': True, 'scope': 'target-process', 'rawPhysicalFilter': dict(active_rf),
                  'physicalFilter': active_rf.get('physicalFilter', 'disabled'),
                  'cursorVisible': False, 'virtualPosition': None}
    elif method == 'pause':
        active_rf = {'mode': 'disabled', 'active': False, 'supported': True, 'physicalFilter': 'disarmed',
                     'enabled': False, 'filterDisabled': True, 'subclassInstalled': False, 'faulted': False}
        result = {'paused': True, 'session': LEASE, 'epoch': 1, 'dispatchSuspended': True,
                  'virtualApisPassThrough': True, 'physicalFilter': 'disarmed',
                  'physicalFilterDisabled': True, 'rawPhysicalFilter': dict(active_rf),
                  'heldKeys': 0, 'heldButtons': 0, 'overlayHidden': True, 'pendingVirtualWork': 0,
                  'releaseUncertain': []}
    elif method == 'resume':
        result = {'active': True, 'scope': 'target-process', 'resumed': True, 'epoch': 1,
                  'virtualStateReset': True, 'observeBeforeActing': True,
                  'rawPhysicalFilter': {'mode': 'disabled', 'active': False, 'supported': True, 'physicalFilter': 'disabled',
                                        'enabled': False, 'filterDisabled': True, 'subclassInstalled': False, 'faulted': False}}
    elif method in ('close', 'shutdown'):
        result = {'closed': True}
    else:
        result = {'active': True, 'scope': 'target-process'}
    sys.stdout.write(json.dumps({'id': ident, 'result': result}) + '\n')
    sys.stdout.flush()
    if method == 'shutdown':
        break
'''


def test_stage_b_auto_arms_on_attach_and_resume_and_shows_target_overlay(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from winhands import overlay
    script = tmp_path / 'stage_b_lifecycle.py'
    script.write_text(STAGE_B_LIFECYCLE_HOST, encoding='utf8')
    ov_events = []
    fake_ov = SimpleNamespace(
        show_target=lambda hwnd, **kw: ov_events.append(('show', hwnd, kw.get('provider'), kw.get('state'))),
        set_provider=lambda p: ov_events.append(('provider', p)),
        hide=lambda: ov_events.append(('hide',)),
    )
    monkeypatch.setattr(overlay, 'window_overlay', lambda: fake_ov, raising=False)
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (456, '789'))
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: None)
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: True)
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb: PauseHotkey(cb, vk=0x87, modifiers=UNLIKELY))
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\BackgroundMouse.exe')
    monkeypatch.setitem(background_mode._state, 'provider', 'antigravity')
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), 'ok'], timeout=timeout))
    try:
        armed = background_mode.input_mode('background', targets=[123])
        assert armed['physicalIsolation'] == 'active'
        assert ('show', 123, 'antigravity', 'thinking') in ov_events
        paused = background_mode.input_pause(True)
        assert paused['physicalIsolation'] == 'disabled'
        assert ('hide',) in ov_events
        resumed = background_mode.input_pause(False)
        assert resumed['physicalIsolation'] == 'active'
        assert ov_events[-1] == ('show', 123, 'antigravity', 'thinking')
    finally:
        background_mode.input_mode('normal')
        monkeypatch.setitem(background_mode._state, 'provider', 'claude')


def test_stage_b_incompatibility_fails_closed_and_stays_disarmed(tmp_path, monkeypatch):
    script = tmp_path / 'stage_b_unsupported.py'
    script.write_text(STAGE_B_LIFECYCLE_HOST, encoding='utf8')
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (456, '789'))
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: None)
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: True)
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb: PauseHotkey(cb, vk=0x87, modifiers=UNLIKELY))
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\BackgroundMouse.exe')
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), 'unsupported'], timeout=timeout))
    with pytest.raises(Exception, match='incompatible'):
        background_mode.input_mode('background', targets=[123])
    status = background_mode.input_status()
    assert status['mode'] == 'disarmed' and status['targets'] == [] and 'incompatible' in status['lastProblem']
    assert background_mode._state['pins'] == {} and background_mode._state['host'] is None
    background_mode.input_mode('normal')


def _stage_b_lab(tmp_path, monkeypatch, host_mode):
    from types import SimpleNamespace
    from winhands import overlay
    script = tmp_path / 'stage_b_refused.py'
    script.write_text(STAGE_B_LIFECYCLE_HOST, encoding='utf8')
    fake_ov = SimpleNamespace(show_target=lambda hwnd, **kw: None, set_provider=lambda p: None, hide=lambda: None)
    monkeypatch.setattr(overlay, 'window_overlay', lambda: fake_ov, raising=False)
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (456, '789'))
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: None)
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: True)
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb: PauseHotkey(cb, vk=0x87, modifiers=UNLIKELY))
    monkeypatch.setitem(background_mode._state, 'posted_pids', set())
    monkeypatch.setitem(background_mode._state, 'fallbacks', {})
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\BackgroundMouse.exe')
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), host_mode], timeout=timeout))


def test_stage_b_refusal_on_attach_takes_the_posted_route(tmp_path, monkeypatch):
    # A target that refuses the isolation filter (a modal dialog up, or the DLL left inert there by an earlier
    # rejection) must not fail the whole activation: the process takes the posted route.
    _stage_b_lab(tmp_path, monkeypatch, 'refused')
    try:
        status = background_mode.input_mode('background', targets=[123])
        assert status['mode'] == 'background' and status['state'] == 'ACTIVE' and status['route'] == 'posted'
        assert 'isolation refused' in background_mode._state['sessions']['123'].reason
        assert (456, '789') in background_mode._state['posted_pids']
        assert background_mode._state['host'] is None  # the host stopped, so an inert DLL disarms its filter
    finally:
        background_mode.input_mode('normal')


def test_chord_that_breaks_the_lease_degrades_to_posted_instead_of_failing(tmp_path, monkeypatch):
    # Ctrl+A in Spanish Notepad ("Abrir") opens a modal dialog: the chord lands, then re-arming the filter on
    # resume is refused. The window must stay usable on the posted route, not leave the session broken.
    from types import SimpleNamespace
    from winhands import background_actions as actions
    _stage_b_lab(tmp_path, monkeypatch, 'refused_after_resume')
    sent = []
    helper = SimpleNamespace(identity=SimpleNamespace(target_pid=456), _state=None,
                             request=lambda method, params: sent.append((method, params['vkey'], params['action'])))
    monkeypatch.setitem(actions._chord_helpers, '123', helper)
    try:
        background_mode.input_mode('background', targets=[123])
        session = background_mode._state['sessions']['123']
        assert background_mode.input_status()['route'] == 'native'
        with background_mode._lifecycle:  # as press() holds it through _action()
            actions._native_chord(session, [(0x11, False), (0x41, False)], 1, 0, 0)
        assert sent == [('key', 0x11, 'down'), ('key', 0x41, 'down'), ('key', 0x41, 'up'), ('key', 0x11, 'up')]
        current = background_mode._state['sessions']['123']
        assert current.route == 'posted' and current.state == 'ACTIVE' and 'after chord' in current.reason
        assert (456, '789') in background_mode._state['posted_pids'] and background_mode._state['host'] is None
        assert background_mode.input_status()['mode'] == 'background'
    finally:
        background_mode.input_mode('normal')


def test_derive_physical_isolation_reports_unsupported_honestly():
    out = background_mode._derive_physical_isolation(
        {'rawPhysicalFilter': {'enabled': False, 'supported': False, 'physicalFilter': 'unsupported',
                               'unsupportedReason': 'directinput-unsupported'}},
        None,
    )
    assert out == 'directinput-unsupported'


ADOPT_HOST = r'''
import json, sys
mode = sys.argv[1]
for line in sys.stdin:
    req = json.loads(line)
    ident, method, params = req['id'], req['method'], req.get('params', {})
    if method == 'status':
        result = {'backend': 'standalone-win32-messages', 'vendorRequired': False}
    elif method == 'open':
        hwnd = params['targetHwnd']
        lease = ('a' if hwnd == '123' else 'b' if hwnd == '456' else 'c') * 32
        result = {'session': lease, 'targetHwnd': hwnd, 'targetPid': 456,
                  'targetProcessStartUtcTicks': '789', 'target': {'hwnd': hwnd, 'pid': 456}}
    elif method == 'attach':
        if mode == 'fail_second' and params['session'] == 'b' * 32:
            sys.stdout.write(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'attach rejected'}}) + '\n')
            sys.stdout.flush()
            continue
        result = {'active': True, 'scope': 'target-process'}
    elif method in ('close', 'shutdown'):
        result = {'closed': True}
    else:
        result = {'active': True, 'scope': 'target-process'}
    sys.stdout.write(json.dumps({'id': ident, 'result': result}) + '\n')
    sys.stdout.flush()
    if method == 'shutdown':
        break
'''


def test_adopt_target_and_zorder_keep_behind_foreground(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from winhands import overlay
    script = tmp_path / 'adopt_host.py'
    script.write_text(ADOPT_HOST, encoding='utf8')
    ov_events, z_calls = [], []
    fake_ov = SimpleNamespace(
        show_target=lambda hwnd, **kw: ov_events.append(('show', hwnd, kw.get('state'))),
        set_provider=lambda p: None,
        hide=lambda: ov_events.append(('hide',)),
    )
    monkeypatch.setattr(overlay, 'window_overlay', lambda: fake_ov, raising=False)
    monkeypatch.setattr(background_mode, 'identify', lambda hwnd: (456, '789'))
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: background_mode._state['pins'].__setitem__(hwnd, f'pin-{hwnd}'))
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: hwnd in background_mode._state['pins'])
    monkeypatch.setattr(background_mode, '_unpin', lambda hwnd: background_mode._state['pins'].pop(hwnd, None))
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb: PauseHotkey(cb, vk=0x87, modifiers=UNLIKELY))
    monkeypatch.setattr(background_mode, '_keep_behind_foreground', lambda h, fg=None: z_calls.append((str(h), fg)) or True)
    monkeypatch.setenv('WINHANDS_NATIVE_HOST', r'C:\lab\BackgroundMouse.exe')

    # 1. Normal mode rejects adopt_target
    with pytest.raises(input_policy.BackgroundBlockedError):
        background_mode.adopt_target(123)

    # 2. Activate on 123, switch/adopt existing 123, then adopt new 456
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), 'ok'], timeout=timeout))
    try:
        background_mode.input_mode('background', targets=[123])
        assert ('123', None) in z_calls
        z_calls.clear()
        ov_events.clear()

        same = background_mode.adopt_target(123)
        assert same['target'] == '123' and ('123', None) in z_calls and ov_events == [('show', 123, 'thinking')]

        adopted = background_mode.adopt_target(456)
        assert adopted['target'] == '456'
        assert sorted(t['hwnd'] for t in adopted['targets']) == ['123', '456']
        assert ('456', None) in z_calls and ov_events[-1] == ('show', 456, 'thinking')

        # Invalid handle rejected cleanly
        with pytest.raises(ValueError):
            background_mode.adopt_target('abc')
    finally:
        background_mode.input_mode('normal')

    # 3. The host refusing 456 gives 456 the posted route without breaking the live native lease on 123
    monkeypatch.setattr(background_mode, 'NativeHost', lambda path, *, timeout=5: _JsonLineProcess([sys.executable, str(script), 'fail_second'], timeout=timeout))
    try:
        background_mode.input_mode('background', targets=[123])
        st = background_mode.adopt_target(456)
        assert st['mode'] == 'background' and st['target'] == '456' and st['state'] == 'ACTIVE'
        routes = {t['hwnd']: t['route'] for t in st['targets']}
        assert routes == {'123': 'native', '456': 'posted'}
        assert 'attach rejected' in background_mode._state['sessions']['456'].reason
        assert background_mode._state['sessions']['123'].request('move', {'x': 1, 'y': 2})['active'] is True
    finally:
        background_mode.input_mode('normal')


def test_set_provider_caches_cursor_theme_per_session_and_handles_failure(lab, monkeypatch):
    theme_calls = []
    monkeypatch.setitem(background_mode._state, 'provider', 'claude')
    try:
        background_mode.input_mode('background', targets=[123])
        session = background_mode._state['sessions']['123']
        assert session._theme_provider == 'claude'
        monkeypatch.setattr(session, 'cursor_theme', lambda p: theme_calls.append(p) or {'ok': True, 'provider': p})
        # Same provider as _theme_provider -> no redundant IPC
        background_mode.set_provider('claude')
        assert theme_calls == []
        # New provider -> sends once and caches; repeat skips IPC
        background_mode.set_provider('codex')
        assert theme_calls == ['codex'] and session._theme_provider == 'codex'
        background_mode.set_provider('codex')
        assert theme_calls == ['codex']
        # Alias 'agy' normalizes to 'antigravity'
        res_agy = background_mode.set_provider('agy')
        assert res_agy['provider'] == 'antigravity' and theme_calls[-1] == 'antigravity'
        # Failure does NOT overwrite _theme_provider
        def fail_theme(p):
            theme_calls.append(('fail', p))
            raise RuntimeError('ipc fail')
        monkeypatch.setattr(session, 'cursor_theme', fail_theme)
        background_mode.set_provider('claude')
        assert theme_calls == ['codex', 'antigravity', ('fail', 'claude')]
        assert session._theme_provider == 'antigravity'
    finally:
        background_mode.input_mode('normal')
        monkeypatch.setitem(background_mode._state, 'provider', 'claude')


def test_background_only_mode_reports_background_idle_and_never_normal(lab):
    input_policy.lock_background_only()
    try:
        assert background_mode.input_status()['mode'] == 'background-idle'
        st = background_mode.input_mode('background', targets=[123])
        assert st['mode'] == 'background' and st['target'] == '123'
        closed = background_mode.input_close()
        assert closed['mode'] == 'disarmed'
        idle = background_mode.input_mode('normal')
        assert idle['mode'] == 'background-idle' and not input_policy.is_normal()
    finally:
        input_policy._unlock_for_tests()
        background_mode.input_mode('normal')
    assert background_mode.input_status()['mode'] == 'normal' and input_policy.is_normal()


def test_provider_aliases_normalize_and_dedupe_cursor_theme_ipc(lab, monkeypatch):
    assert background_mode._normalize_provider('google') == 'antigravity'
    assert background_mode._normalize_provider('Gemini') == 'antigravity'
    assert background_mode._normalize_provider('agy') == 'antigravity'
    assert background_mode._normalize_provider('openai') == 'codex'
    assert background_mode._normalize_provider('anthropic') == 'claude'

    theme_calls = []
    monkeypatch.setitem(background_mode._state, 'provider', 'claude')
    try:
        background_mode.input_mode('background', targets=[123])
        session = background_mode._state['sessions']['123']
        monkeypatch.setattr(session, 'cursor_theme', lambda p: theme_calls.append(p) or {'ok': True, 'provider': p})
        res_google = background_mode.set_provider('google')
        assert res_google['provider'] == 'antigravity'
        assert theme_calls == ['antigravity']
        # Equivalent aliases map to the already-cached 'antigravity' theme without extra IPC.
        background_mode.set_provider('agy')
        background_mode.set_provider('gemini')
        background_mode.set_provider('antigravity')
        assert theme_calls == ['antigravity']
    finally:
        background_mode.input_mode('normal')
        monkeypatch.setitem(background_mode._state, 'provider', 'claude')


def test_keep_behind_foreground_pushes_hwnd_bottom_and_respects_guards(monkeypatch):
    from types import SimpleNamespace
    from winhands import uia

    uia_calls = []
    swp_calls = []
    valid_windows = {123}

    fake_u32 = SimpleNamespace(
        IsWindow=lambda h: h in valid_windows,
        SetWindowPos=lambda h, after, x, y, cx, cy, flags: swp_calls.append((h, after, x, y, cx, cy, flags)) or True,
    )
    monkeypatch.setattr(background_mode, '_user32', fake_u32)
    monkeypatch.setattr(
        uia,
        '_keep_behind_foreground',
        lambda hwnd, user_fg=None, u32=None: uia_calls.append((hwnd, user_fg, u32 is fake_u32)) or True,
    )

    assert background_mode._keep_behind_foreground(123, user_fg=999) is True
    assert uia_calls[-1] == (123, 999, True)
    assert swp_calls == [(123, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0400)]

    # Never push hwnd to HWND_BOTTOM if caller explicitly identifies hwnd as user_fg.
    assert background_mode._keep_behind_foreground(123, user_fg=123) is True
    assert len(swp_calls) == 1

    # Synthetic / invalid HWNDs are guarded by IsWindow.
    assert background_mode._keep_behind_foreground(456, user_fg=999) is True
    assert len(swp_calls) == 1

    # Zero or non-numeric handles exit safely without calling SetWindowPos.
    assert background_mode._keep_behind_foreground(0, user_fg=999) is True
    assert background_mode._keep_behind_foreground('not-a-hwnd', user_fg=999) is True
    assert len(swp_calls) == 1


def test_configurable_pause_hotkey_and_owner_conflict_hint(lab, tmp_path, monkeypatch):
    from winhands import pause_hotkey
    monkeypatch.setattr(background_mode, '_OWNER_FILE', tmp_path / 'bg_owner.json')
    monkeypatch.setattr(background_mode, 'PauseHotkey', lambda cb, *a: PauseHotkey(cb, vk=a[0] if a else 0x87, modifiers=a[1] if len(a) > 1 else UNLIKELY))
    monkeypatch.setenv('WINHANDS_PAUSE_HOTKEY', 'Shift+Ctrl+Alt+Win+F24')
    status = background_mode.input_mode('background', targets=[123])
    assert status['pauseHotkey'] == 'Ctrl+Alt+Shift+Win+F24'
    assert (tmp_path / 'bg_owner.json').is_file()
    background_mode.input_close()
    assert not (tmp_path / 'bg_owner.json').exists()

    holder = PauseHotkey(lambda: None, vk=0x87, modifiers=UNLIKELY)
    holder.start()
    try:
        (tmp_path / 'bg_owner.json').write_text('{"pid":999999,"hostPid":888888,"targets":["123"],"hotkey":"Ctrl+Alt+Shift+Win+F24"}', encoding='utf8')
        monkeypatch.setattr(background_mode, '_pid_alive', lambda pid: pid == 999999)
        with pytest.raises(HotkeyConflict, match='999999'):
            background_mode.input_mode('background', targets=[123])
    finally:
        holder.stop()


def test_minimized_target_is_restored_silently_on_attach_and_resume(lab, monkeypatch):
    from types import SimpleNamespace
    iconic = [True]
    calls = []
    fake_u32 = SimpleNamespace(
        GetWindowThreadProcessId=lambda h, p: 1,
        SetPropW=lambda h, n, v: True,
        GetPropW=lambda h, n: 1,
        RemovePropW=lambda h, n: 1,
        IsWindowVisible=lambda h: True,
        IsIconic=lambda h: iconic[0],
        ShowWindow=lambda h, cmd: (calls.append(('show', h, cmd)), iconic.__setitem__(0, False))[1] or True,
        SetWindowPos=lambda h, after, x, y, cx, cy, flags: calls.append(('swp', h, after)) or True,
        GetForegroundWindow=lambda: 999,
        IsWindow=lambda h: True,
    )
    monkeypatch.setattr(background_mode, '_user32', fake_u32)
    monkeypatch.setattr(background_mode, '_set_dwm_cloak', lambda h, on: (calls.append(('cloak', h, on)), True)[1])
    monkeypatch.setattr(background_mode, '_pin', lambda hwnd: None)
    monkeypatch.setattr(background_mode, '_check_pin', lambda hwnd: True)
    background_mode.input_mode('background', targets=[123])
    assert ('cloak', 123, True) in calls and ('show', 123, 4) in calls and ('swp', 123, 1) in calls and ('cloak', 123, False) in calls
    assert calls.index(('cloak', 123, True)) < calls.index(('show', 123, 4)) < calls.index(('swp', 123, 1)) < calls.index(('cloak', 123, False))
    calls.clear()
    iconic[0] = True
    background_mode.input_pause(True)
    background_mode.input_pause(False)
    assert calls.index(('cloak', 123, True)) < calls.index(('show', 123, 4)) < calls.index(('swp', 123, 1)) < calls.index(('cloak', 123, False))

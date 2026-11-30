"""Posted-message fallback route: degrade on native refusal, held-key replay, closed-dialog pruning. Fakes only."""
from types import SimpleNamespace

import pytest

from winhands import background_mode as mode, input_policy, server
from winhands.background import BackgroundRemoteError, NativeSession


class FakeNative(NativeSession):
    """A NativeSession whose host refuses every input (what the DLL does in some apps)."""

    def __init__(self, hwnd, pid=456, ticks='789'):
        self._identity = SimpleNamespace(session='n' * 32, target_hwnd=hwnd, target_pid=pid, start_ticks=ticks)
        self._state, self._failed, self._closed, self._epoch = 'ACTIVE', False, False, 0

    def request(self, method, params=None):
        self._failed = True
        raise BackgroundRemoteError('native_error', 'Target attachment rejected input')


class FakePosted:
    route = 'posted'

    def __init__(self, hwnd, *, expected_pid, expected_start_ticks, reason=''):
        self.identity = SimpleNamespace(session='p' * 32, target_hwnd=hwnd, target_pid=expected_pid,
                                        start_ticks=expected_start_ticks)
        self.reason, self.state, self._failed, self._epoch, self.calls = reason, 'ACTIVE', False, 0, []

    def request(self, method, params=None):
        self.calls.append((method, params))
        return {'active': True}

    def close(self):
        return {'closed': True}


@pytest.fixture
def lab(monkeypatch):
    from winhands import background_actions as actions
    poisoned = []
    host = SimpleNamespace(_closed=False, _failure=None, _child=None, _poison=lambda why: poisoned.append(why))
    monkeypatch.setattr(mode, 'PostedSession', FakePosted)
    monkeypatch.setattr(mode, '_state', {**mode._state, 'host': host, 'sessions': {}, 'current': None,
                                         'pins': {}, 'needs_observation': set(), 'posted_pids': set()})
    monkeypatch.setattr(actions, '_validate', lambda s: None)
    monkeypatch.setattr(actions, '_held', {})
    monkeypatch.setattr(mode.time, 'sleep', lambda s: None)
    input_policy._enter_background()
    yield actions, poisoned
    input_policy._enter_normal()


def test_native_refusal_degrades_to_posted_replays_held_keys_and_stops_the_host(lab):
    actions, poisoned = lab
    native = FakeNative('123')
    mode._state['sessions']['123'] = native
    mode._state['current'] = '123'
    actions._held[native.identity.session] = [('key', 0xA2)]       # Ctrl went down natively before the refusal
    actions._send(native, 'key', {'vkey': 0x41, 'action': 'down'})
    posted = mode._state['sessions']['123']
    assert isinstance(posted, FakePosted) and 'rejected' in posted.reason
    assert posted.calls == [('key', {'vkey': 0xA2, 'action': 'down'}), ('key', {'vkey': 0x41, 'action': 'down'})]
    assert poisoned and mode._state['host'] is None                # owner death disarms the DLL's filter
    assert (456, '789') in mode._state['posted_pids']               # that process stays on the posted route
    assert actions._held[posted.identity.session] == [('key', 0xA2), ('key', 0x41)]
    assert actions._live(native) is posted


def test_pause_and_bad_arguments_never_degrade(lab):
    actions, poisoned = lab
    assert not actions._degradable(BackgroundRemoteError('paused', 'x'))
    assert not actions._degradable(BackgroundRemoteError('invalid_argument', 'x'))
    assert actions._degradable(BackgroundRemoteError('native_error', 'Target attachment rejected input'))


def test_closed_dialog_hands_the_target_back_to_its_owner(lab, monkeypatch):
    owner, dialog = FakePosted('100', expected_pid=1, expected_start_ticks='1'), FakePosted('200', expected_pid=1, expected_start_ticks='1')
    mode._state['sessions'].update({'100': owner, '200': dialog})
    mode._state.update(current='200', owners={'200': '100'})
    monkeypatch.setattr(mode, '_window_exists', lambda h: h != 200)
    monkeypatch.setattr(mode, '_sync_window_overlay', lambda state='thinking': None)
    assert mode.prune_closed() is True
    assert list(mode._state['sessions']) == ['100'] and mode._state['current'] == '100'
    assert mode.prune_closed() is False


def test_state_line_is_short_and_only_says_what_blocks(monkeypatch):
    monkeypatch.setattr(mode, 'prune_closed', lambda: False)
    st = {'mode': 'background', 'target': '123', 'state': 'ACTIVE', 'pausedBy': None,
          'needsObservation': False, 'lastProblem': 'old problem'}
    assert server._bg_state_line(st) == 'background ACTIVE target=123'
    st.update(state='PAUSED', pausedBy='user')
    line = server._bg_state_line(st)
    assert 'paused by user' in line and 'last problem: old problem' in line
    assert 'no target' in server._bg_state_line({'mode': 'background-idle', 'target': None, 'state': None})


def test_coordinate_and_uia_actions_glide_the_drawn_cursor(lab, monkeypatch):
    actions, _ = lab
    marks = []
    monkeypatch.setattr(mode, 'mark', lambda x, y, click=False: marks.append((x, y, click)))
    posted = FakePosted('123', expected_pid=1, expected_start_ticks='1')
    mode._state['sessions']['123'] = posted
    mode._state['current'] = '123'
    actions._send(posted, 'move', {'x': 10, 'y': 20})
    actions._send(posted, 'button', {'button': 'left', 'action': 'down'})
    actions._send(posted, 'button', {'button': 'left', 'action': 'up'})
    from winhands.uia import Desk
    Desk._bg_mark({'rect': (100, 200, 140, 220)}, click=True)
    assert marks == [(10, 20, False), (10, 20, True), (120, 210, True)]


def test_pill_names_winhands_and_the_pause_key(monkeypatch):
    monkeypatch.setitem(mode._state, 'hotkey_label', 'Ctrl+Shift+P')
    assert mode.pill_text() == 'winhands trabajando · Ctrl+Shift+P pausa'

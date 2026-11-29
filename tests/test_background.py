"""Exercise the private transport with real pipes, never desktop input."""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from winhands.background import (
    NativeHost, NativeSession, _JsonLineProcess, BackgroundProtocolError, BackgroundRemoteError,
    BackgroundPaused, BackgroundActionInterrupted, BackgroundPauseFailed,
)


HOST = r'''
import json, os, sys, time
sys.stdout.reconfigure(encoding='utf8')
mode, logfile = sys.argv[1:]
for line in sys.stdin.buffer:
    request = json.loads(line)
    with open(logfile, 'a', encoding='utf8') as log:
        log.write(json.dumps(request) + '\n')
    ident, method = request['id'], request['method']
    if method == 'status':
        result = {'backend': 'wrong' if mode == 'bad_handshake' else 'standalone-win32-messages', 'vendorRequired': False}
    elif method == 'shutdown':
        if mode == 'shutdown_hang': time.sleep(10)
        result = {'closed': True}
    elif method == 'open':
        result = {'session': 'a' * 32, 'targetHwnd': '123', 'targetPid': 456,
                  'targetProcessStartUtcTicks': '789', 'target': {'hwnd': '123', 'pid': 456}}
        if mode == 'stale_start': result['targetProcessStartUtcTicks'] = '790'
        if mode == 'wrong_root': result['targetHwnd'] = '124'
        if mode == 'wrong_pid': result['targetPid'] = 457
        if mode == 'bool_pid': result['targetPid'] = True
        if mode == 'bad_lease': result['session'] = '../foreign'
        if mode == 'nested_root': result['target']['hwnd'] = '124'
        if mode == 'nested_pid': result['target']['pid'] = 457
        if mode == 'missing_target': del result['target']
        if mode == 'scalar_open': result = []
        if mode == 'two_leases' and request['params']['targetHwnd'] == '124':
            result.update(session='b' * 32, targetHwnd='124', target={'hwnd': '124', 'pid': 456})
    elif method == 'attach':
        if mode == 'attach_error':
            print(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'attach failed'}}), flush=True)
            continue
        result = {'active': mode != 'inactive_attach', 'scope': 'target-process'}
    elif method in ('move', 'text', 'button', 'key', 'input_status', 'close'):
        if mode == 'invalid_arg' and method == 'move' and request['params'].get('x') == -999:
            print(json.dumps({'id': ident, 'error': {'code': 'invalid_argument', 'message': 'Coordinate outside pinned target client bounds'}}), flush=True)
            continue
        if mode == 'action_error' and method == 'text':
            print(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'action failed'}}), flush=True)
            continue
        if mode == 'action_timeout' and method == 'text': time.sleep(10)
        if mode == 'close_error' and method == 'close':
            print(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'cleanup unknown'}}), flush=True)
            continue
        result = {'closed': True} if method == 'close' else {'active': True, 'scope': 'target-process'}
        if mode == 'bad_action' and method == 'text': result = []
        if mode == 'bad_close' and method == 'close': result = {'closed': False}
    elif method == 'echo':
        result = {'params': request['params'], 'id': ident, 'pid': os.getpid()}
    elif method == 'array':
        result = [{'hwnd': '123'}]
    elif method == 'remote_error':
        print(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'fixture rejected'}}), flush=True)
        continue
    elif method == 'break':
        if mode == 'eof': sys.exit(0)
        if mode == 'timeout': time.sleep(10)
        if mode == 'malformed': raw = b'not-json\n'
        elif mode == 'utf8': raw = b'\xff\n'
        elif mode == 'oversized': raw = b'x' * (1024 * 1024 + 2) + b'\n'
        elif mode == 'duplicate': raw = ('{"id":%d,"id":%d,"result":{}}\n' % (ident, ident)).encode()
        elif mode == 'wrong_id': raw = json.dumps({'id': ident + 1, 'result': {}}).encode() + b'\n'
        elif mode == 'bool_id': raw = b'{"id":true,"result":{}}\n'
        elif mode == 'scalar': raw = json.dumps({'id': ident, 'result': 1}).encode() + b'\n'
        elif mode == 'both': raw = json.dumps({'id': ident, 'result': {}, 'error': {'code': 'x', 'message': 'x'}}).encode() + b'\n'
        elif mode == 'bool_code': raw = json.dumps({'id': ident, 'error': {'code': True, 'message': 'x'}}).encode() + b'\n'
        elif mode == 'nan': raw = ('{"id":%d,"result":{"value":NaN}}\n' % ident).encode()
        elif mode == 'exponent': raw = ('{"id":%d,"result":{"value":1e999}}\n' % ident).encode()
        elif mode == 'unsolicited': raw = (json.dumps({'id': ident, 'result': {}}) + '\n' + json.dumps({'id': 999, 'result': {}}) + '\n').encode()
        sys.stdout.buffer.write(raw); sys.stdout.buffer.flush()
        continue
    print(json.dumps({'id': ident, 'result': result}, ensure_ascii=False), flush=True)
    if method == 'status' and mode == 'stall_read': time.sleep(10)
    if method == 'shutdown':
        if mode == 'graceful_shutdown': time.sleep(.075)
        if mode == 'shutdown_lingers': time.sleep(10)
        break
'''


def start(tmp_path, mode='normal', timeout=1):
    log = tmp_path / 'requests.jsonl'
    process = _JsonLineProcess([sys.executable, '-S', '-u', '-c', HOST, mode, str(log)], timeout=timeout)
    return process, log


def requests(log):
    return [json.loads(line) for line in log.read_text(encoding='utf8').splitlines()]


def test_handshake_unicode_arrays_remote_errors_and_idempotent_close(tmp_path):
    host, log = start(tmp_path)
    try:
        assert host.request('echo', {'text': 'ñ 😀'})['params'] == {'text': 'ñ 😀'}
        assert host.request('array') == [{'hwnd': '123'}]
        with pytest.raises(BackgroundRemoteError, match='fixture rejected') as error:
            host.request('remote_error')
        assert error.value.code == 'native_error'
        assert host.request('echo')['id'] == 5
    finally:
        host.close(); host.close()
    assert host._child.poll() is not None
    assert [item['id'] for item in requests(log)] == list(range(1, 7))


def test_concurrent_callers_serialize_without_crossed_replies(tmp_path):
    host, log = start(tmp_path)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda n: host.request('echo', {'n': n}), range(12)))
        assert [result['params']['n'] for result in results] == list(range(12))
        ids = [request['id'] for request in requests(log)]
        assert ids == list(range(1, 14))
    finally:
        host.close()


@pytest.mark.parametrize('mode', ['eof', 'malformed', 'utf8', 'oversized', 'duplicate', 'wrong_id', 'bool_id', 'scalar', 'both', 'bool_code', 'nan', 'exponent', 'timeout'])
def test_unknown_channel_outcome_poison_kills_and_never_replays(tmp_path, mode):
    host, log = start(tmp_path, mode, timeout=2)
    if mode == 'timeout':
        host._timeout = .15
    started = time.monotonic()
    try:
        with pytest.raises(BackgroundProtocolError, match='no automatic retry'):
            host.request('break')
        with pytest.raises(BackgroundProtocolError):
            host.request('echo', {'must_not_be_sent': True})
        assert host._child.poll() is not None
        assert [item['method'] for item in requests(log)] == ['status', 'break']
        assert time.monotonic() - started < 3
    finally:
        host.close()


def test_unsolicited_output_invalidates_channel(tmp_path):
    host, log = start(tmp_path, 'unsolicited')
    try:
        try:
            host.request('break')
        except BackgroundProtocolError:
            pass
        deadline = time.monotonic() + 1
        while host._failure is None and time.monotonic() < deadline:
            time.sleep(.01)
        with pytest.raises(BackgroundProtocolError):
            host.request('echo')
        assert [item['method'] for item in requests(log)] == ['status', 'break']
    finally:
        host.close()


def test_deadline_includes_blocked_pipe_write(tmp_path):
    host, log = start(tmp_path, 'stall_read', timeout=2)
    host._timeout = .15
    try:
        with pytest.raises(BackgroundProtocolError):
            host.request('echo', {'text': 'x' * 60000})
        assert host._child.poll() is not None
        assert [item['method'] for item in requests(log)] == ['status']
    finally:
        host.close()


def test_close_is_bounded_even_when_shutdown_never_answers(tmp_path):
    host, log = start(tmp_path, 'shutdown_hang', timeout=2)
    host._timeout = .15
    started = time.monotonic()
    with pytest.raises(BackgroundProtocolError, match='timeout'):
        host.close()
    host.close()
    assert time.monotonic() - started < 2
    assert host._child.poll() is not None
    assert [item['method'] for item in requests(log)] == ['status', 'shutdown']


def test_shutdown_ack_allows_host_cleanup_before_normal_exit(tmp_path):
    host, _ = start(tmp_path, 'graceful_shutdown')
    host.close()
    assert host._child.poll() == 0


def test_shutdown_ack_cannot_leave_a_lingering_host(tmp_path):
    host, _ = start(tmp_path, 'shutdown_lingers')
    started = time.monotonic()
    host.close()
    assert time.monotonic() - started < 2
    assert host._child.poll() is not None


def test_local_validation_does_not_write_or_advance_request_ids(tmp_path):
    host, log = start(tmp_path)
    try:
        for params in [[], {'value': float('nan')}, {'text': '\ud800'}, {'text': 'x' * 65536}]:
            with pytest.raises(ValueError):
                host.request('echo', params)
        assert host.request('echo')['id'] == 2
        assert [item['method'] for item in requests(log)] == ['status', 'echo']
    finally:
        host.close()


def test_native_host_requires_explicit_existing_absolute_exe(tmp_path):
    for path in ['BackgroundMouse.exe', tmp_path / 'missing.exe', tmp_path]:
        with pytest.raises(ValueError):
            NativeHost(path)


def test_incompatible_handshake_fails_closed(tmp_path):
    with pytest.raises(BackgroundProtocolError, match='handshake'):
        start(tmp_path, 'bad_handshake')


def session(host):
    return NativeSession(host, '123', expected_pid=456, expected_start_ticks='789')


def test_session_pins_identity_and_closes_only_its_lease(tmp_path):
    from dataclasses import FrozenInstanceError
    host, log = start(tmp_path)
    try:
        target = session(host)
        assert target.identity.target_hwnd == '123'
        assert target.identity.target_pid == 456
        assert target.identity.start_ticks == '789'
        with pytest.raises(FrozenInstanceError):
            target.identity.session = 'foreign'
        assert target.attach()['active'] is True
        target.request('move', {'x': 10, 'y': 20})
        target.request('text', {'text': 'ñ 😀', 'childHwnd': '321'})
        assert target.close() == {'closed': True}
        assert target.close() == {'closed': True}
        assert host.request('status')['vendorRequired'] is False
        frames = requests(log)
        assert [item['method'] for item in frames] == ['status', 'open', 'attach', 'move', 'text', 'close', 'status']
        assert all(item['params']['session'] == 'a' * 32 for item in frames[2:6])
        with pytest.raises(BackgroundProtocolError, match='closed'):
            target.request('move', {'x': 1, 'y': 2})
    finally:
        host.close()


@pytest.mark.parametrize('mode', ['stale_start', 'wrong_root', 'wrong_pid', 'bool_pid', 'bad_lease', 'nested_root', 'nested_pid', 'missing_target', 'scalar_open'])
def test_untrusted_open_identity_poisons_host_without_foreign_close(tmp_path, mode):
    host, log = start(tmp_path, mode)
    try:
        with pytest.raises(BackgroundProtocolError, match='identity'):
            session(host)
        with pytest.raises(BackgroundProtocolError):
            host.request('status')
        assert host._child.poll() is not None
        assert [item['method'] for item in requests(log)] == ['status', 'open']
    finally:
        host.close()


@pytest.mark.parametrize('hwnd,pid,ticks', [('0', 456, '789'), ('00123', 456, '789'), ('123', True, '789'), ('123', 0, '789'), ('123', 456, 789), ('123', 456, '0')])
def test_session_requires_prior_explicit_identity_without_open(tmp_path, hwnd, pid, ticks):
    host, log = start(tmp_path)
    try:
        with pytest.raises(ValueError):
            NativeSession(host, hwnd, expected_pid=pid, expected_start_ticks=ticks)
        assert [item['method'] for item in requests(log)] == ['status']
    finally:
        host.close()


@pytest.mark.parametrize('method,params', [('move', {'x': 1, 'y': 2}), ('text', {'session': 'foreign'}), ('text', {'targetHwnd': '124'}), ('open', {}), ('shutdown', {})])
def test_session_rejects_unsafe_calls_and_stays_disarmed(tmp_path, method, params):
    host, log = start(tmp_path)
    try:
        target = session(host)
        if method != 'move': target.attach()
        before = len(requests(log))
        with pytest.raises((ValueError, BackgroundProtocolError)):
            target.request(method, params)
        with pytest.raises(BackgroundProtocolError, match='disarmed'):
            target.attach()
        assert len(requests(log)) == before
        target.close(); target.close()
        assert requests(log)[-1] == {'id': before + 1, 'method': 'close', 'params': {'session': 'a' * 32}}
    finally:
        host.close()


@pytest.mark.parametrize('mode', ['attach_error', 'inactive_attach', 'action_error', 'bad_action', 'action_timeout'])
def test_session_operation_failure_disarms_without_replay(tmp_path, mode):
    host, log = start(tmp_path, mode, timeout=2)
    if mode == 'action_timeout':
        host._timeout = .15
    try:
        target = session(host)
        with pytest.raises((BackgroundProtocolError, BackgroundRemoteError)):
            target.attach()
            target.request('text', {'text': 'one attempt'})
        before = len(requests(log))
        with pytest.raises(BackgroundProtocolError, match='disarmed'):
            target.request('text', {'text': 'must not replay'})
        assert len(requests(log)) == before
        try:
            target.close()
        except BackgroundProtocolError:
            assert mode == 'action_timeout'
        if mode == 'action_timeout':
            with pytest.raises(BackgroundProtocolError): target.close()
        else:
            target.close()
        frames = requests(log)
        assert sum(item['method'] == 'text' for item in frames) <= 1
        assert sum(item['method'] == 'close' for item in frames) == (0 if mode == 'action_timeout' else 1)
        assert not any(item['method'] == 'shutdown' for item in frames)
    finally:
        host.close()


@pytest.mark.parametrize('mode', ['close_error', 'bad_close'])
def test_unconfirmed_close_preserves_failure_without_replaying_or_claiming_success(tmp_path, mode):
    host, log = start(tmp_path, mode)
    try:
        target = session(host)
        for _ in range(2):
            with pytest.raises((BackgroundProtocolError, BackgroundRemoteError)):
                target.close()
        assert [item['method'] for item in requests(log)] == ['status', 'open', 'close']
        assert host._child.poll() is not None
        with pytest.raises(BackgroundProtocolError):
            host.request('status')
    finally:
        host.close()


def test_closing_one_lease_keeps_other_host_lease_usable(tmp_path):
    host, log = start(tmp_path, 'two_leases')
    try:
        first = session(host)
        second = NativeSession(host, '124', expected_pid=456, expected_start_ticks='789')
        first.close(); first.close()
        assert second.attach()['active'] is True
        second.request('move', {'x': 1, 'y': 2})
        second.close()
        assert [item['params']['session'] for item in requests(log) if item['method'] == 'close'] == ['a' * 32, 'b' * 32]
        assert not any(item['method'] == 'shutdown' for item in requests(log))
    finally:
        host.close()


# Mirrors the native host: the stdin reader signals a pause while the worker is still busy.
PAUSE_HOST = r'''
import json, queue, sys, threading, time
mode = sys.argv[1]
requests, paused, out = queue.Queue(), threading.Event(), threading.Lock()
LEASE = 'a' * 32
def reply(value):
    with out:
        sys.stdout.write(json.dumps(value) + '\n'); sys.stdout.flush()
def ack(epoch):
    value = {'paused': True, 'session': LEASE, 'epoch': epoch, 'dispatchSuspended': True, 'virtualApisPassThrough': True,
             'physicalFilter': 'not-implemented', 'physicalFilterDisabled': True, 'heldKeys': 0, 'heldButtons': 0,
             'overlayHidden': True, 'pendingVirtualWork': 0, 'releaseUncertain': []}
    if mode == 'incomplete_ack': del value['virtualApisPassThrough']
    if mode == 'held_ack': value['heldKeys'] = 1
    if mode == 'bool_held_ack': value['heldButtons'] = False
    if mode == 'foreign_ack': value['session'] = 'b' * 32
    if mode == 'stale_ack': value['epoch'] = 0
    if mode == 'visible_ack': value['overlayHidden'] = False
    return value
def work():
    epoch = 0
    while True:
        request = requests.get(); ident, method, params = request['id'], request['method'], request['params']
        if method == 'shutdown':
            reply({'id': ident, 'result': {'closed': True}}); return
        if method == 'status': result = {'backend': 'standalone-win32-messages', 'vendorRequired': False}
        elif method == 'open': result = {'session': LEASE, 'targetHwnd': '123', 'targetPid': 456,
                                         'targetProcessStartUtcTicks': '789', 'target': {'hwnd': '123', 'pid': 456}}
        elif method == 'drag':
            for _ in range(300):
                if paused.is_set(): break
                time.sleep(.01)
            if paused.is_set():
                reply({'id': ident, 'error': {'code': 'paused', 'message': 'Action cancelled by pause'}}); continue
            result = {'active': True, 'scope': 'target-process'}
        elif method == 'pause':
            if mode == 'pause_hang': time.sleep(10)
            epoch += 1; result = ack(epoch)
        elif method == 'resume':
            paused.clear()
            result = {'active': True, 'scope': 'target-process', 'resumed': True, 'epoch': params['epoch'],
                      'virtualStateReset': True, 'observeBeforeActing': True}
            if mode == 'stale_resume': result['epoch'] = params['epoch'] + 1
        elif method == 'close': result = {'closed': True}
        elif method == 'move' and params.get('x') == -1:
            reply({'id': ident, 'error': {'code': 'native_error', 'message': 'Coordinate outside pinned target client bounds'}}); continue
        else: result = {'active': True, 'scope': 'target-process', 'method': method}
        reply({'id': ident, 'result': result})
worker = threading.Thread(target=work); worker.start()
for line in sys.stdin:
    request = json.loads(line)
    if request['method'] == 'pause': paused.set()
    requests.put(request)
    if request['method'] == 'shutdown': break
worker.join()
'''


def pause_session(tmp_path, mode='ok'):
    script = tmp_path / 'pause_host.py'
    script.write_text(PAUSE_HOST, encoding='utf8')
    host = _JsonLineProcess([sys.executable, str(script), mode], timeout=5)
    session = NativeSession(host, '123', expected_pid=456, expected_start_ticks='789')
    session.attach()
    return host, session


def test_pause_enters_while_an_action_is_blocked_and_resume_rebuilds_from_empty(tmp_path):
    host, session = pause_session(tmp_path)
    try:
        with ThreadPoolExecutor(1) as pool:
            drag = pool.submit(session.request, 'drag', {'to': {'x': 5, 'y': 5}})
            time.sleep(.2)
            started = time.monotonic()
            ack = session.pause()
            assert time.monotonic() - started < 1
            with pytest.raises(BackgroundActionInterrupted):
                drag.result(timeout=5)
        assert session.state == 'PAUSED' and ack['epoch'] == 1 and ack['heldKeys'] == 0
        assert session.pause() is ack, 'a repeated pause reports the confirmed pause without a new request'
        with pytest.raises(BackgroundPaused):
            session.request('move', {'x': 1, 'y': 1})
        resumed = session.resume()
        assert resumed['resumed'] is True and resumed['observeBeforeActing'] is True and session.state == 'ACTIVE'
        assert session.request('move', {'x': 1, 'y': 1})['method'] == 'move'
        assert session.close() == {'closed': True}
    finally:
        host.close()


@pytest.mark.parametrize('mode', ['incomplete_ack', 'held_ack', 'bool_held_ack', 'foreign_ack', 'stale_ack', 'visible_ack'])
def test_unconfirmed_pause_ack_fails_closed_and_kills_own_host(tmp_path, mode):
    host, session = pause_session(tmp_path, mode)
    try:
        with pytest.raises(BackgroundPauseFailed):
            session.pause()
        assert session.state == 'PAUSE_FAILED'
        assert host._child.wait(timeout=2) is not None, 'owner death disarms the target DLL'
        for call in (session.resume, lambda: session.request('move', {'x': 1, 'y': 1})):
            with pytest.raises(BackgroundProtocolError):
                call()
    finally:
        host.close()


def test_pause_deadline_rejects_new_actions_then_reports_pause_failed(tmp_path):
    host, session = pause_session(tmp_path, 'pause_hang')
    try:
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(session.pause, .4)
            time.sleep(.1)
            assert session.state == 'PAUSING'
            with pytest.raises(BackgroundPaused):
                session.request('move', {'x': 1, 'y': 1})
            started = time.monotonic()
            with pytest.raises(BackgroundPauseFailed):
                pending.result(timeout=5)
            assert time.monotonic() - started < 1
        assert session.state == 'PAUSE_FAILED' and host._child.wait(timeout=2) is not None
    finally:
        host.close()


def test_pause_still_suspends_a_session_disarmed_by_an_action_error(tmp_path):
    host, session = pause_session(tmp_path)
    try:
        with pytest.raises(BackgroundRemoteError):
            session.request('move', {'x': -1, 'y': 1})
        ack = session.pause()
        assert ack['virtualApisPassThrough'] is True and session.state == 'PAUSED'
        with pytest.raises(BackgroundProtocolError):
            session.resume()
        assert session.close() == {'closed': True}
    finally:
        host.close()


def test_resume_requires_confirmed_pause_and_matching_epoch(tmp_path):
    host, session = pause_session(tmp_path)
    try:
        with pytest.raises(BackgroundProtocolError):
            session.resume()
        assert session.state == 'ACTIVE' and session.request('move', {'x': 1, 'y': 1})
    finally:
        host.close()
    host, session = pause_session(tmp_path, 'stale_resume')
    try:
        session.pause()
        with pytest.raises(BackgroundProtocolError):
            session.resume()
        assert session.state == 'RESUME_FAILED', 'an unconfirmed resume must not keep reading PAUSED'
        with pytest.raises(BackgroundPauseFailed):
            session.pause()  # never answers from the stale cached ack
        assert host._child.wait(timeout=5) is not None, 'own host stopped: owner death detaches the target'
        with pytest.raises(BackgroundProtocolError):
            session.request('move', {'x': 1, 'y': 1})
    finally:
        host.close()


def test_pause_hotkey_toggles_the_session_even_while_an_action_is_blocked(tmp_path):
    import ctypes
    from winhands.pause_hotkey import MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, PauseHotkey
    post = ctypes.WinDLL('user32').PostThreadMessageW
    host, session = pause_session(tmp_path)
    toggled = []
    hotkey = PauseHotkey(lambda: toggled.append(session.resume() if session.state == 'PAUSED' else session.pause()), vk=0x87, modifiers=MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_WIN)
    hotkey.start()

    def press_and_wait(count):
        assert post(hotkey.thread_id, 0x0312, hotkey.id, 0)  # WM_HOTKEY, as Windows posts it for the combination
        for _ in range(300):
            if len(toggled) >= count:
                return toggled[-1]
            time.sleep(.01)
        raise AssertionError('hotkey press not handled')

    try:
        with ThreadPoolExecutor(1) as pool:
            drag = pool.submit(session.request, 'drag', {'to': {'x': 5, 'y': 5}})
            time.sleep(.2)
            ack = press_and_wait(1)
            with pytest.raises(BackgroundActionInterrupted):
                drag.result(timeout=5)
        assert session.state == 'PAUSED' and ack['paused'] is True
        assert press_and_wait(2)['resumed'] is True and session.state == 'ACTIVE'
        assert session.request('move', {'x': 1, 'y': 1})
    finally:
        hotkey.stop()
        host.close()


STAGE_B_HOST = r'''
import json, sys
sys.stdout.reconfigure(encoding='utf8')
legacy = sys.argv[1] == 'legacy'
LEASE = 'a' * 32
raw_filter_state = {'physicalFilter': 'partial', 'profile': 'raw-windowproc-individual',
                    'enabled': False, 'filterDisabled': True, 'subclassInstalled': False, 'faulted': False}
for line in sys.stdin:
    req = json.loads(line)
    ident, method, params = req['id'], req['method'], req.get('params', {})
    if method == 'status':
        result = {'backend': 'standalone-win32-messages', 'vendorRequired': False}
    elif method == 'open':
        result = {'session': LEASE, 'targetHwnd': '123', 'targetPid': 456,
                  'targetProcessStartUtcTicks': '789', 'target': {'hwnd': '123', 'pid': 456}}
    elif method == 'attach':
        result = {'active': True, 'scope': 'target-process', 'rawPhysicalFilter': raw_filter_state}
    elif method == 'raw_filter':
        raw_filter_state = {
            'physicalFilter': 'partial', 'profile': params['profile'],
            'enabled': params['enabled'], 'filterDisabled': not params['enabled'],
            'subclassInstalled': params['enabled'], 'faulted': False,
        }
        result = raw_filter_state
    elif method == 'cursor_theme':
        if legacy:
            print(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': 'Unknown method cursor_theme'}}), flush=True)
            continue
        result = {'applied': True, 'provider': params['provider'],
                  'primary': params.get('primary'), 'secondary': params.get('secondary')}
    elif method == 'input_status':
        result = {'active': True, 'scope': 'target-process', 'rawPhysicalFilter': raw_filter_state,
                  'cursorVisible': True, 'virtualPosition': {'x': 40, 'y': 50}}
    elif method in ('move', 'close', 'shutdown'):
        result = {'closed': True} if method in ('close', 'shutdown') else {'moved': True, 'active': True, 'scope': 'target-process'}
    else:
        print(json.dumps({'id': ident, 'error': {'code': 'native_error', 'message': f'Unknown method {method}'}}), flush=True)
        continue
    print(json.dumps({'id': ident, 'result': result}), flush=True)
    if method == 'shutdown':
        break
'''


def test_native_session_raw_filter_cursor_theme_and_peek_status(tmp_path):
    script = tmp_path / 'stage_b_host.py'
    script.write_text(STAGE_B_HOST, encoding='utf8')
    import sys
    host = _JsonLineProcess([sys.executable, str(script), 'stageb'], timeout=5)
    try:
        session = NativeSession(host, '123', expected_pid=456, expected_start_ticks='789')
        session.attach()
        rf = session.raw_filter(True)
        assert rf['enabled'] is True and rf['subclassInstalled'] is True
        theme = session.cursor_theme('codex', primary='#10A37F', secondary='#FFFFFF')
        assert theme == {'applied': True, 'provider': 'codex', 'primary': '#10A37F', 'secondary': '#FFFFFF'}
        only_provider = session.cursor_theme('claude')
        assert only_provider == {'applied': True, 'provider': 'claude', 'primary': None, 'secondary': None}
        st = session.peek_status()
        assert st['cursorVisible'] is True and st['virtualPosition'] == {'x': 40, 'y': 50}
        with pytest.raises(ValueError):
            session.raw_filter('yes')
        session.close()
    finally:
        host.close()


def test_cursor_theme_unknown_method_on_legacy_host_never_disarms_session(tmp_path):
    script = tmp_path / 'stage_b_legacy.py'
    script.write_text(STAGE_B_HOST, encoding='utf8')
    import sys
    host = _JsonLineProcess([sys.executable, str(script), 'legacy'], timeout=5)
    try:
        session = NativeSession(host, '123', expected_pid=456, expected_start_ticks='789')
        session.attach()
        res = session.cursor_theme('codex')
        assert res == {'supported': False, 'provider': 'codex'}
        assert session.state == 'ACTIVE' and session._failed is False
        assert session.request('move', {'x': 5, 'y': 6})['moved'] is True
        session.close()
    finally:
        host.close()


def test_invalid_argument_remote_error_is_recoverable_and_keeps_session_alive(tmp_path):
    host, _ = start(tmp_path, 'invalid_arg')
    try:
        target = session(host)
        target.attach()
        with pytest.raises(ValueError, match='outside pinned target client bounds'):
            target.request('move', {'x': -999, 'y': 10})
        assert target._failed is False and target.state == 'ACTIVE'
        assert target.request('move', {'x': 5, 'y': 6})['active'] is True
        target.close()
    finally:
        host.close()

"""Internal native-host transport. No public background mode is enabled here."""
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
import queue
import re
import subprocess
import threading
import time


class BackgroundProtocolError(RuntimeError):
    """The channel is unusable and input must not be retried automatically."""


class BackgroundRemoteError(RuntimeError):
    """The native host rejected an operation."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(f'{code}: {message}')


class BackgroundPaused(RuntimeError):
    """The session is pausing or paused; the action was not sent."""


class BackgroundActionInterrupted(RuntimeError):
    """A pause cancelled the in-flight action; its partial outcome is uncertain and is never replayed."""


class BackgroundPauseFailed(BackgroundProtocolError):
    """The pause was not confirmed; the own host was killed so the target DLL disarms on owner death."""


class _JsonLineProcess:
    def __init__(self, command, *, timeout=5):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('A finite positive native request timeout is required')
        self._timeout = timeout
        self._requests = threading.RLock()
        self._state = threading.Lock()
        self._stopping = threading.Lock()
        self._writing = threading.Lock()
        self._next_id = 1
        self._pending = {}
        self._failure = None
        self._closed = self._closing = False
        self._writer = None
        try:
            self._child = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
        except OSError as error:
            raise BackgroundProtocolError(f'Native host unavailable: {error}; no automatic retry') from error
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        try:
            status = self.request('status')
            if not isinstance(status, dict) or status.get('backend') != 'standalone-win32-messages' or status.get('vendorRequired') is not False:
                raise self._poison('Incompatible native status handshake')
        except BackgroundRemoteError as error:
            raise self._poison(f'Native status handshake rejected: {error}') from error

    def _stop_child(self):
        with self._stopping:
            if self._child.poll() is None:
                try:
                    self._child.kill()
                except OSError:
                    pass
            try:
                self._child.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                return
            for stream in (self._child.stdin, self._child.stdout):
                try:
                    stream.close()
                except OSError:
                    pass

    def _poison(self, reason):
        with self._state:
            if self._failure is None:
                self._failure = BackgroundProtocolError(f'{reason}; outcome unknown; no automatic retry')
            waiting, self._pending = self._pending, {}
            for slot in waiting.values():
                try:
                    slot.put_nowait(None)
                except queue.Full:
                    pass
            failure = self._failure
        self._stop_child()
        return failure

    @staticmethod
    def _object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key')
            result[key] = value
        return result

    @staticmethod
    def _number(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError('Non-finite JSON value')
        return result

    def _read(self):
        try:
            while True:
                line = self._child.stdout.readline(1024 * 1024 + 1)
                if not line:
                    with self._state:
                        expected_exit = self._closed or self._closing and not self._pending
                    if not expected_exit:
                        self._poison('Native host EOF')
                    return
                if len(line) > 1024 * 1024 or not line.endswith(b'\n'):
                    raise ValueError('Oversized or incomplete native frame')
                value = json.loads(line.decode('utf8'), object_pairs_hook=self._object,
                                   parse_float=self._number,
                                   parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Non-finite JSON value')))
                if not isinstance(value, dict) or set(value) not in ({'id', 'result'}, {'id', 'error'}) or type(value['id']) is not int:
                    raise ValueError('Invalid native response envelope')
                if 'result' in value and not isinstance(value['result'], (dict, list)):
                    raise ValueError('Invalid native result')
                if 'error' in value:
                    error = value['error']
                    if not isinstance(error, dict) or type(error.get('code')) not in (str, int, float) or not isinstance(error.get('message'), str):
                        raise ValueError('Invalid native error')
                with self._state:
                    slot = self._pending.pop(value['id'], None)
                    if slot is None:
                        raise ValueError('Unexpected native stdout or response ID mismatch')
                    slot.put_nowait(value)
        except (OSError, ValueError, RecursionError, queue.Full) as error:
            self._poison(f'Invalid native channel: {error}')

    def _write(self, payload):
        try:
            remaining = memoryview(payload)
            with self._writing:  # action and control frames never interleave
                while remaining:
                    with self._state:
                        if self._failure or self._closed:
                            return
                    written = self._child.stdin.write(remaining)
                    if not written:
                        raise OSError('Native stdin ended')
                    remaining = remaining[written:]
        except (OSError, ValueError) as error:
            self._poison(f'Native write failed: {error}')

    def request(self, method, params=None):
        with self._requests:
            return self._exchange(method, params, self._timeout, 'Native request timeout')

    def control(self, method, params, timeout):
        """Control lane: skips the action lock so it enters while an action is still pending."""
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('A finite positive control timeout is required')
        return self._exchange(method, params, timeout, 'Native control timeout')

    def _exchange(self, method, params, timeout, timeout_reason):
        if not isinstance(method, str) or not method or params is not None and not isinstance(params, dict):
            raise ValueError('Native method and object parameters required')
        body = json.dumps({'method': method, 'params': params or {}},
                          ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(body.encode('utf8')) + 32 > 65536:
            raise ValueError('Native request exceeds 64KiB')
        slot = queue.Queue(maxsize=1)
        with self._state:
            if self._failure:
                raise self._failure
            if self._closed:
                raise BackgroundProtocolError('Native channel closed; no automatic retry')
            ident = self._next_id
            self._next_id += 1
            self._pending[ident] = slot
        payload = ('{"id":%d,' % ident + body[1:] + '\n').encode('utf8')
        deadline = time.monotonic() + timeout
        # A wedged reader must not leave the COM executor blocked in pipe.write.
        self._writer = threading.Thread(target=self._write, args=(payload,), daemon=True)
        self._writer.start()
        try:
            response = slot.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise self._poison(timeout_reason) from None
        with self._state:
            failure = self._failure
        if failure:
            self._stop_child()
            raise failure
        if response is None:
            raise BackgroundProtocolError('Native channel failed; outcome unknown; no automatic retry')
        if 'error' in response:
            raise BackgroundRemoteError(response['error']['code'], response['error']['message'])
        return response['result']

    def close(self):
        with self._requests:
            if self._closed:
                return
            self._closing = True
            try:
                if self._failure is None:
                    self.request('shutdown')
                    try:
                        self._child.wait(timeout=.5)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                self._closed = True
                self._stop_child()


class NativeHost(_JsonLineProcess):
    """Launch only an explicitly supplied local native executable."""

    def __init__(self, executable, *, timeout=15):
        path = Path(executable)
        if str(path).startswith('\\\\') or not path.is_absolute() or path.suffix.lower() != '.exe' or not path.is_file():
            raise ValueError('Explicit existing absolute local .exe path required')
        super().__init__([str(path)], timeout=timeout)


@dataclass(frozen=True)
class _NativeIdentity:
    session: str
    target_hwnd: str
    target_pid: int
    start_ticks: str


class NativeSession:
    """One explicitly observed target lease; never opens or retargets on failure."""

    _operations = {
        'move': {'x', 'y'}, 'smooth': {'x', 'y', 'from', 'ticks'},
        'button': {'button', 'action'}, 'drag': {'from', 'to', 'button', 'ticks'},
        'scroll': {'delta', 'horizontal'}, 'text': {'text', 'childHwnd'},
        'key': {'vkey', 'action', 'childHwnd', 'extended'}, 'input_status': set(),
        'raw_filter': {'enabled', 'profile'},
        'cursor_theme': {'provider', 'primary', 'secondary'},
    }

    @staticmethod
    def _decimal(value):
        return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,18}', value) is not None and int(value) <= 9223372036854775807

    def __init__(self, host, target_hwnd, *, expected_pid, expected_start_ticks):
        if not self._decimal(target_hwnd) or type(expected_pid) is not int or not 0 < expected_pid <= 4294967295 or not self._decimal(expected_start_ticks):
            raise ValueError('Explicit HWND, observed PID and process start ticks required')
        self._host = host
        self._lock = threading.RLock()
        self._control = threading.Lock()
        self._failed = self._closed = self._attached = False
        self._close_error = None
        self._state = 'ACTIVE'
        self._pause_ack = None
        self._epoch = 0
        self._last_status = None
        opened = host.request('open', {'targetHwnd': target_hwnd})
        if (not isinstance(opened, dict) or not isinstance(opened.get('session'), str)
                or re.fullmatch(r'[0-9a-f]{32}', opened['session']) is None
                or opened.get('targetHwnd') != target_hwnd
                or type(opened.get('targetPid')) is not int or opened['targetPid'] != expected_pid
                or opened.get('targetProcessStartUtcTicks') != expected_start_ticks
                or not isinstance(opened.get('target'), dict)
                or opened['target'].get('hwnd') != target_hwnd
                or type(opened['target'].get('pid')) is not int or opened['target']['pid'] != expected_pid):
            # Unknown ownership cannot be cleaned up by trusting the returned lease ID.
            raise host._poison('Untrusted native lease identity')
        self._identity = _NativeIdentity(opened['session'], target_hwnd, expected_pid, expected_start_ticks)

    @property
    def identity(self):
        return self._identity

    @property
    def state(self):
        """ACTIVE, PAUSING, PAUSED, PAUSE_FAILED or RESUME_FAILED."""
        return self._state

    def _ready(self):
        if self._closed or self._failed:
            raise BackgroundProtocolError('Native session closed or disarmed; no automatic retry')
        if self._state != 'ACTIVE':
            raise BackgroundPaused(f'Native session is {self._state}; action not sent')

    @staticmethod
    def _result(value, *, attached=False):
        if (not isinstance(value, dict)
                or any(value.get(flag, False) is not False for flag in ('rawDeliveryFailure', 'rawOverflow', 'inputQueueFailed', 'keyboardRestoreUnknown'))
                or attached and (value.get('active') is not True or value.get('scope') != 'target-process')):
            raise BackgroundProtocolError('Invalid or failed native session result; no automatic retry')
        return value

    def attach(self):
        with self._lock:
            self._ready()
            try:
                if self._attached:
                    raise BackgroundProtocolError('Native session already attached')
                result = self._result(self._host.request('attach', {'session': self.identity.session}), attached=True)
                self._attached = True
                self._last_status = dict(result)
                return result
            except Exception:
                self._failed = True
                raise

    @staticmethod
    def _is_unsupported_method(error):
        code = (getattr(error, 'code', None) or '').lower()
        message = str(error).lower()
        return (
            code in ('unsupported', 'unsupported_method', 'unknown_method', 'method_not_found', 'not_implemented', 'invalid_method')
            or any(token in message for token in ('unknown method', 'unsupported', 'not supported', 'not implemented', 'unrecognized method', 'unknown command'))
        )

    def request(self, method, params=None):
        with self._lock:
            self._ready()
            try:
                if method not in self._operations or params is not None and not isinstance(params, dict):
                    raise ValueError('Unsupported native session operation or parameters')
                owned = dict(params or {})
                if owned.keys() - self._operations[method]:
                    raise ValueError('Unexpected or overriding native session parameters')
                if method != 'input_status' and not self._attached:
                    raise BackgroundProtocolError('Native attachment required before input')
                owned['session'] = self.identity.session
                result = self._host.request(method, owned)
                checked = self._result(result, attached=method == 'input_status' and self._attached)
                if method == 'input_status':
                    prior = dict(self._last_status) if isinstance(self._last_status, dict) else {}
                    prior.update(checked)
                    self._last_status = prior
                elif method == 'raw_filter':
                    prior = dict(self._last_status) if isinstance(self._last_status, dict) else {}
                    prior['rawPhysicalFilter'] = checked
                    self._last_status = prior
                return checked
            except BackgroundPaused:
                raise
            except BackgroundRemoteError as error:
                if error.code == 'paused' and self._state in ('PAUSING', 'PAUSED'):
                    raise BackgroundActionInterrupted(f'{method} cancelled by pause; partial outcome uncertain; no automatic retry') from error
                if error.code == 'invalid_argument':
                    # Pre-dispatch validation error (e.g., out-of-bounds coord): no input sent, session stays alive.
                    raise ValueError(str(error)) from error
                if method == 'cursor_theme' and self._is_unsupported_method(error):
                    raise
                self._failed = True
                raise
            except Exception:
                self._failed = True
                raise

    def peek_status(self):
        """Non-blocking status check for telemetry probes; never disarms an active session on optional poll errors."""
        if not self._lock.acquire(blocking=False):
            return dict(self._last_status) if isinstance(self._last_status, dict) else {}
        try:
            if self._closed or self._failed or self._state != 'ACTIVE':
                return {}
            checked = self._result(self._host.request('input_status', {'session': self.identity.session}),
                                   attached=self._attached)
            prior = dict(self._last_status) if isinstance(self._last_status, dict) else {}
            prior.update(checked)
            self._last_status = prior
            return prior
        except Exception:
            return dict(self._last_status) if isinstance(self._last_status, dict) else {}
        finally:
            self._lock.release()

    def raw_filter(self, enabled, profile='exclusive-physical-isolation'):
        """Toggle or inspect the target's physical raw-input isolation filter."""
        if type(enabled) is not bool:
            raise ValueError('raw_filter enabled must be a bool')
        params = {'enabled': enabled}
        if profile is not None:
            if not isinstance(profile, str) or not profile.strip():
                raise ValueError('raw_filter profile must be a non-empty string')
            params['profile'] = profile
        return self.request('raw_filter', params)

    def cursor_theme(self, provider, primary=None, secondary=None):
        """Apply optional provider cursor colors; legacy hosts without cursor_theme leave the session intact."""
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError('cursor_theme provider must be a non-empty string')
        params = {'provider': provider}
        for key, value in (('primary', primary), ('secondary', secondary)):
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f'cursor_theme {key} must be a non-empty string when provided')
                params[key] = value
        try:
            return self.request('cursor_theme', params)
        except BackgroundRemoteError as error:
            if self._is_unsupported_method(error):
                return {'supported': False, 'provider': provider}
            raise

    _ack_flags = ('dispatchSuspended', 'virtualApisPassThrough', 'physicalFilterDisabled', 'overlayHidden')
    _ack_zero = ('heldKeys', 'heldButtons', 'pendingVirtualWork')

    def _confirmed(self, ack):
        if (not isinstance(ack, dict) or ack.get('paused') is not True or ack.get('session') != self.identity.session
                or type(ack.get('epoch')) is not int or ack['epoch'] <= self._epoch
                or any(ack.get(flag) is not True for flag in self._ack_flags)
                or any(type(ack.get(count)) is not int or ack[count] != 0 for count in self._ack_zero)
                or not isinstance(ack.get('physicalFilter'), str)
                or not isinstance(ack.get('releaseUncertain'), list)
                or not all(isinstance(item, str) for item in ack['releaseUncertain'])):
            raise BackgroundProtocolError('Incomplete, foreign or stale pause acknowledgement')
        return ack

    def pause(self, timeout=1.5):
        """Suspend all virtualization. Enters while an action is pending; a missing or partial ack is PAUSE_FAILED."""
        with self._control:
            # A session disarmed by an action error may still hold a live attachment: pausing it is the way out.
            if self._closed:
                raise BackgroundProtocolError('Native session closed; nothing left to pause')
            if self._state in ('PAUSE_FAILED', 'RESUME_FAILED'):
                raise BackgroundPauseFailed(f'Native session is {self._state}; own host stopped')
            if self._state == 'PAUSED':
                return self._pause_ack
            self._state = 'PAUSING'
            try:
                ack = self._confirmed(self._host.control('pause', {'session': self.identity.session}, timeout))
            except Exception as error:
                self._state, self._failed = 'PAUSE_FAILED', True
                # Owner death is the bounded recovery: the target DLL disarms its hooks without our host.
                self._host._poison('Pause unconfirmed')
                raise BackgroundPauseFailed(f'Pause unconfirmed: {error}; own host stopped; restoration unverified') from error
            self._epoch, self._pause_ack, self._state = ack['epoch'], ack, 'PAUSED'
            self._last_status = None
            return ack

    def resume(self):
        """Re-validate and re-attach from empty virtual state; the caller must observe before acting again."""
        with self._control, self._lock:
            if self._closed or self._failed or self._state != 'PAUSED':
                raise BackgroundProtocolError(f'Native session is {self._state}; resume requires a confirmed pause')
            try:
                result = self._result(self._host.request('resume', {'session': self.identity.session, 'epoch': self._epoch}),
                                      attached=self._attached)
                if result.get('resumed') is not True or result.get('epoch') != self._epoch or result.get('virtualStateReset') is not True:
                    raise BackgroundProtocolError('Unconfirmed native resume; no automatic retry')
            except Exception:
                # The host may already be virtualizing again: stop it rather than keep reporting PAUSED.
                self._state, self._failed = 'RESUME_FAILED', True
                self._host._poison('Resume unconfirmed')
                raise
            self._state, self._pause_ack, self._last_status = 'ACTIVE', None, dict(result)
            return result

    def close(self):
        with self._lock:
            if self._closed:
                if self._close_error:
                    raise self._close_error
                return {'closed': True}
            self._closed = True
            self._failed = True
            try:
                result = self._host.request('close', {'session': self.identity.session})
                if not isinstance(result, dict) or result.get('closed') is not True:
                    raise BackgroundProtocolError('Native lease cleanup unconfirmed; no automatic retry')
                return result
            except Exception as error:
                self._close_error = error
                self._host._poison('Native lease cleanup unconfirmed')
                raise

"""Public background input lifecycle for `run`: input_mode / input_target / input_status / input_pause / input_close.

Authorizes explicit top-level windows, opens and attaches one native lease each, and reserves the user's
Ctrl+P pause hotkey for the whole session. Desktop helpers stay quarantined by input_policy while the
mode is not normal; an error or close never returns to normal by itself.
"""
import atexit
import ctypes
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid
from ctypes import wintypes

from . import input_policy
from .background import BackgroundRemoteError, NativeHost, NativeSession
from .posted import PostedSession
from .pause_hotkey import HotkeyConflict, PauseHotkey, parse_hotkey

_DEFAULT_HOST = Path(__file__).resolve().parent / 'native' / 'BackgroundMouse.exe'
if _DEFAULT_HOST.is_file():
    os.environ.setdefault('WINHANDS_NATIVE_HOST', str(_DEFAULT_HOST))

_FILETIME_EPOCH_TICKS = 504911232000000000  # .NET ticks at 1601-01-01 UTC, the FILETIME origin
_user32 = ctypes.WinDLL('user32', use_last_error=True)
_kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
_user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_user32.SetPropW.argtypes, _user32.SetPropW.restype = (wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE), wintypes.BOOL
_user32.GetPropW.argtypes, _user32.GetPropW.restype = (wintypes.HWND, wintypes.LPCWSTR), wintypes.HANDLE
_user32.RemovePropW.argtypes, _user32.RemovePropW.restype = (wintypes.HWND, wintypes.LPCWSTR), wintypes.HANDLE
_user32.IsWindowVisible.argtypes, _user32.IsWindowVisible.restype = (wintypes.HWND,), wintypes.BOOL
_user32.IsIconic.argtypes, _user32.IsIconic.restype = (wintypes.HWND,), wintypes.BOOL
_user32.ShowWindow.argtypes, _user32.ShowWindow.restype = (wintypes.HWND, ctypes.c_int), wintypes.BOOL
_user32.GetForegroundWindow.argtypes, _user32.GetForegroundWindow.restype = (), wintypes.HWND
_user32.IsWindow.argtypes, _user32.IsWindow.restype = (wintypes.HWND,), wintypes.BOOL
_user32.SetWindowPos.argtypes = (
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
)
_user32.SetWindowPos.restype = wintypes.BOOL
_kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL

_OWNER_FILE = Path.home() / '.winhands' / 'bg_owner.json'
_lifecycle = threading.RLock()  # actions fix their target; pause control never waits behind this lock
_pause_lock = threading.Lock()  # serializes hotkey toggle vs input_pause without blocking on _lifecycle
_state = {'host': None, 'sessions': {}, 'current': None, 'hotkey': None, 'hotkey_label': 'Ctrl+P',
          'problem': None, 'paused_by': None, 'leftover': None, 'pins': {},
          'needs_observation': set(), 'provider': 'claude',
          'posted_pids': set()}  # (pid, start ticks) whose process the native DLL cannot drive: posted route


def _pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    handle = _kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        return bool(_kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
    finally:
        _kernel32.CloseHandle(handle)


def _write_owner():
    try:
        host = _state.get('host')
        child = getattr(host, '_child', None) if host is not None else None
        payload = {
            'pid': os.getpid(),
            'ppid': os.getppid(),
            'hostPid': getattr(child, 'pid', None),
            'targets': list(_state['sessions']),
            'hotkey': _state.get('hotkey_label', 'Ctrl+P'),
            'updatedAt': time.time(),
        }
        _OWNER_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _OWNER_FILE.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload), encoding='utf8')
        tmp.replace(_OWNER_FILE)
    except Exception:
        pass


def _clear_owner():
    try:
        if not _OWNER_FILE.is_file():
            return
        data = json.loads(_OWNER_FILE.read_text(encoding='utf8'))
        if data.get('pid') == os.getpid():
            _OWNER_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _describe_owner_conflict():
    try:
        if not _OWNER_FILE.is_file():
            return ''
        data = json.loads(_OWNER_FILE.read_text(encoding='utf8'))
        pid = data.get('pid')
        if pid == os.getpid() or not _pid_alive(pid):
            return ''
        host_pid = data.get('hostPid')
        targets = data.get('targets') or []
        hk = data.get('hotkey') or 'Ctrl+P'
        return (f' (held by active winhands-background PID {pid}'
                f'{f", host PID {host_pid}" if host_pid else ""}, targets={targets}, hotkey={hk}; '
                f'call done() there, stop that process, or set WINHANDS_PAUSE_HOTKEY=Ctrl+Shift+P)')
    except Exception:
        return ''


def _set_dwm_cloak(hwnd, on):
    try:
        dwm = ctypes.WinDLL('dwmapi')
        dwm.DwmSetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        val = ctypes.c_int(1 if on else 0)
        return dwm.DwmSetWindowAttribute(wintypes.HWND(int(hwnd)), 13, ctypes.byref(val), ctypes.sizeof(val)) == 0
    except Exception:
        return False


def _restore_if_minimized_bg(hwnd):
    """Restore a minimized target silently behind the user's foreground window before open/attach/resume."""
    try:
        h = int(hwnd)
    except (TypeError, ValueError):
        return False
    if h <= 0:
        return False
    is_iconic = getattr(_user32, 'IsIconic', None)
    show_win = getattr(_user32, 'ShowWindow', None)
    swp = getattr(_user32, 'SetWindowPos', None)
    get_fg = getattr(_user32, 'GetForegroundWindow', None)
    if not (callable(is_iconic) and callable(show_win) and is_iconic(h)):
        return False
    fg = get_fg() if callable(get_fg) else 0
    cloaked = _set_dwm_cloak(h, True)
    try:
        show_win(h, 4)  # SW_SHOWNOACTIVATE
        if callable(swp):
            swp(h, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_BOTTOM synchronously before uncloaking
        deadline = time.monotonic() + .2
        while is_iconic(h) and time.monotonic() < deadline:
            time.sleep(.01)
        _keep_behind_foreground(h, user_fg=fg or None)
    finally:
        if cloaked:
            _set_dwm_cloak(h, False)
    return True


def _keep_behind_foreground(hwnd, user_fg=None):
    from . import uia
    res = uia._keep_behind_foreground(hwnd, user_fg=user_fg, u32=_user32)
    try:
        h = int(hwnd)
    except (TypeError, ValueError):
        return res
    if not h:
        return res
    if user_fg is not None:
        try:
            if int(user_fg) == h:
                return res
        except (TypeError, ValueError):
            pass
    try:
        is_win = getattr(_user32, 'IsWindow', None)
        swp = getattr(_user32, 'SetWindowPos', None)
        if callable(swp) and (not callable(is_win) or is_win(h)):
            swp(h, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0400)
    except Exception:
        pass
    return res


def _window_overlay():
    from . import overlay
    factory = getattr(overlay, 'window_overlay', None)
    return factory() if callable(factory) else None


def _hide_window_overlay():
    try:
        win_ov = _window_overlay()
        if win_ov is not None:
            win_ov.hide()
    except Exception:
        pass


def pill_text():
    """What the pill above the target says: that winhands works there, and the key that pauses it."""
    return f"winhands trabajando · {_state.get('hotkey_label') or 'Ctrl+P'} pausa"


def mark(x, y, click=False):
    """Glide the agent cursor drawn over the target to screen (x, y), with a click ripple when `click`.
    Purely visual (never input); a no-op when the overlay is off or not showing."""
    if os.environ.get('WINHANDS_OVERLAY', '1') == '0':
        return
    try:
        from . import overlay
        wov = getattr(overlay, '_window_overlay', None)   # never create an overlay just for a mark
        if wov is not None and not wov._closed:
            wov.point(x, y, click)
    except Exception:
        pass


def _sync_window_overlay(state='thinking'):
    if os.environ.get('WINHANDS_OVERLAY', '1') == '0':
        _hide_window_overlay()
        return
    try:
        win_ov = _window_overlay()
        if win_ov is None:
            return
        current = _state['sessions'].get(_state['current'])
        if current is None or current.state != 'ACTIVE':
            win_ov.hide()
            return
        provider = _state['provider']
        show_target = getattr(win_ov, 'show_target', None)
        if callable(show_target):
            show_target(int(current.identity.target_hwnd), provider=provider, state=state,
                        text=pill_text())
        else:
            win_ov.set_provider(provider)
    except Exception:
        pass


def _normalize_provider(provider):
    n = provider.strip().lower()
    if n == 'custom':
        return 'custom'
    if n in ('claude', 'claude-code', 'anthropic'):
        return 'claude'
    if any(k in n for k in ('antigravity', 'agy', 'gemini', 'google')):
        return 'antigravity'
    if any(k in n for k in ('codex', 'openai', 'chatgpt')):
        return 'codex'
    return provider.strip()


def _sync_cursor_theme(session, provider, *, force=False):
    if not hasattr(session, 'cursor_theme'):
        return
    clean = _normalize_provider(provider)
    if not force and getattr(session, '_theme_provider', None) == clean:
        return
    try:
        session.cursor_theme(clean)
        session._theme_provider = clean
    except Exception:
        pass


def _arm_stage_b(session, attach_result):
    """Arm Stage B physical isolation when supported by native host and sync AI cursor theme."""
    if isinstance(attach_result, dict) and isinstance(attach_result.get('rawPhysicalFilter'), dict):
        session.raw_filter(True, profile='exclusive-physical-isolation')
    _sync_cursor_theme(session, _state['provider'], force=True)


def _derive_physical_isolation(native, session):
    if isinstance(native, dict):
        reported = native.get('physicalIsolation')
        if isinstance(reported, str) and reported:
            return reported
        raw_filter = native.get('rawPhysicalFilter')
        if isinstance(raw_filter, dict):
            if raw_filter.get('faulted'):
                return 'faulted'
            if raw_filter.get('supported') is False or raw_filter.get('physicalFilter') == 'unsupported':
                return str(raw_filter.get('unsupportedReason') or 'unsupported')
            if raw_filter.get('enabled') is True and (raw_filter.get('subclassInstalled') is True or raw_filter.get('active') is True):
                return str(raw_filter.get('physicalFilter') or raw_filter.get('mode') or 'partial')
            if raw_filter.get('enabled') is False or raw_filter.get('filterDisabled') is True:
                return 'disabled'
    if session is None:
        return 'inactive'
    if session.state == 'PAUSED':
        return 'disabled'
    return 'pending-native-sync'


def _session_telemetry(session):
    if session is None or session.state != 'ACTIVE' or getattr(session, '_failed', False) or getattr(session, '_closed', False):
        return {}
    peek = getattr(session, 'peek_status', None)
    if callable(peek):
        data = peek()
        return data if isinstance(data, dict) else {}
    last = getattr(session, '_last_status', None)
    return dict(last) if isinstance(last, dict) else {}


def _pin(hwnd):
    name = 'WinHands.Background.' + uuid.uuid4().hex
    _state['pins'][hwnd] = name  # retain ownership even if the API outcome is uncertain
    if not _user32.SetPropW(int(hwnd), name, 1) or not _check_pin(hwnd):
        raise OSError(ctypes.get_last_error(), 'Cannot bind the authorized window generation')


def _check_pin(hwnd):
    name = _state['pins'].get(hwnd)
    return bool(name and _user32.GetPropW(int(hwnd), name) == 1)


def _unpin(hwnd):
    name = _state['pins'][hwnd]
    value = _user32.GetPropW(int(hwnd), name)
    if value and (value != 1 or _user32.RemovePropW(int(hwnd), name) != 1 or _user32.GetPropW(int(hwnd), name)):
        raise RuntimeError(f'Own generation property cleanup unconfirmed for window {hwnd}')
    _state['pins'].pop(hwnd)


def _hide_normal_overlay():
    server = sys.modules.get('winhands.server')
    overlay = server.state['overlay'] if server else None
    if overlay:
        overlay.hide(0)
        deadline = time.monotonic() + .5
        while any(_user32.IsWindowVisible(h) for h in overlay.windows):
            if time.monotonic() >= deadline:
                raise RuntimeError('Normal overlay did not hide; background activation blocked')
            time.sleep(.01)


def identify(hwnd):
    """PID and process start (UTC .NET ticks) of a window, observed independently of the native host."""
    pid = wintypes.DWORD()
    if type(hwnd) is not int or hwnd <= 0 or not _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        raise ValueError(f'No window {hwnd!r}')
    handle = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError(ctypes.get_last_error(), f'Cannot query process {pid.value}')
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            raise OSError(ctypes.get_last_error(), f'Cannot read start time of process {pid.value}')
    finally:
        _kernel32.CloseHandle(handle)
    return pid.value, str((times[0].dwHighDateTime << 32 | times[0].dwLowDateTime) + _FILETIME_EPOCH_TICKS)


def _hwnd(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0:
        return str(int(value))
    raise ValueError(f'Window handle must be a positive integer, got {value!r}')


def _mode():
    if input_policy.is_normal():
        return 'normal'
    if _state['sessions']:
        return 'background'
    if input_policy.is_background_only() and input_policy._mode == 'background':
        return 'background-idle'
    return 'disarmed'


def _each(action, sessions):
    """Apply to every session even if one fails: a pause must reach all of them."""
    results, failures = {}, []
    for hwnd, session in sessions:
        try:
            results[hwnd] = action(session)
        except Exception as error:
            failures.append((hwnd, error))
    if failures:
        _state['problem'] = '; '.join(f'{hwnd}: {error}' for hwnd, error in failures)
        raise failures[0][1]
    return results


def _pause_all():
    from .background_capture import invalidate
    invalidate()
    _state['needs_observation'].update(_state['sessions'])
    try:
        return _each(lambda s: s.pause(), list(_state['sessions'].items()))
    finally:
        from .background_actions import _held
        for session in list(_state['sessions'].values()):
            if session.state != 'ACTIVE':
                _held.pop(session.identity.session, None)
        _hide_window_overlay()


def _resume_all():
    paused = [(h, s) for h, s in _state['sessions'].items() if s.state == 'PAUSED']
    for hwnd, session in paused:
        _restore_if_minimized_bg(int(hwnd))
        if identify(int(hwnd)) != (session.identity.target_pid, session.identity.start_ticks) or not _check_pin(hwnd):
            raise RuntimeError('Target process or window generation changed; resume blocked')
    _state['needs_observation'].update(h for h, _ in paused)
    results = _each(lambda s: s.resume(), paused)
    _state['paused_by'] = None
    for hwnd, session in paused:
        _arm_stage_b(session, results.get(hwnd))
    _sync_window_overlay('thinking')
    return results


def _toggle():
    """Hotkey press, on the hotkey thread: pause while anything still acts, otherwise resume."""
    with _pause_lock:
        if any(s.state == 'ACTIVE' for s in list(_state['sessions'].values())):
            _state['paused_by'] = 'user'  # set first: the AI must not resume while the pause is in flight
            _pause_all()
        else:
            _resume_all()


def _teardown():
    """Run every cleanup step, even through the emergency stop (server.Killed is a BaseException)."""
    hotkey, host, sessions = _state['hotkey'], _state['host'], list(_state['sessions'].values())
    # Leases first: Ctrl+P stays reserved until no session can act.
    steps = [s.close for s in sessions] + ([hotkey.stop] if hotkey else []) + ([host.close] if host else [])
    steps += [lambda h=h: _unpin(h) for h in list(_state['pins'])]
    steps.append(_hide_window_overlay)
    if hotkey:
        steps.append(lambda: hotkey.thread_alive and hotkey.stop())  # a stop cut short by the kill switch
    errors, interrupt = [], None
    for step in steps:
        try:
            step()
        except BaseException as error:
            errors.append(f'{type(error).__name__}: {error}')
            if not isinstance(error, Exception):
                interrupt = interrupt or error
    _state.update(host=None, sessions={}, current=None, hotkey=None, hotkey_label='Ctrl+P',
                  paused_by=None, needs_observation=set())
    _clear_owner()
    from .background_capture import invalidate
    invalidate()
    from .background_actions import _held
    _held.clear()
    if host is not None and host._child.poll() is None:
        _state['leftover'] = host  # input_mode('normal') waits until this process is gone
    input_policy._disarm()
    if errors:
        _state['problem'] = '; '.join(errors)
    if interrupt is not None:
        raise interrupt
    return errors


def _atexit_cleanup():
    if _state.get('sessions') or _state.get('host') is not None or _state.get('hotkey') is not None:
        try:
            _teardown()
        except BaseException:
            pass


atexit.register(_atexit_cleanup)


def input_status():
    """Mode, current target, per-target pause state, who paused, pause hotkey and the last problem."""
    sessions = _state['sessions']
    current = sessions.get(_state['current'])
    native = _session_telemetry(current)
    raw_pos = native.get('virtualPosition')
    virtual_pos = (
        {'x': raw_pos['x'], 'y': raw_pos['y']}
        if isinstance(raw_pos, dict) and type(raw_pos.get('x')) is int and type(raw_pos.get('y')) is int
        else None
    )
    cursor_visible = bool(native.get('cursorVisible')) if current is not None and current.state == 'ACTIVE' else False
    return {'mode': _mode(), 'target': _state['current'], 'state': current.state if current else None,
            'targets': [{'hwnd': h, 'pid': s.identity.target_pid, 'state': s.state,
                         'route': getattr(s, 'route', 'native')} for h, s in sessions.items()],
            'route': getattr(current, 'route', 'native') if current is not None else None,
            'pausedBy': _state['paused_by'], 'pauseHotkey': _state.get('hotkey_label', 'Ctrl+P'),
            'hotkeyKeyUpReachesForeground': True,
            'needsObservation': _state['current'] in _state['needs_observation'],
            'capabilities': ['move', 'move_rel', 'click_at', 'press', 'key', 'type', 'type_keys', 'wheel', 'drag',
                             'virtual-cursor', 'observe:shot', 'show', 'click_xy'],
            'physicalIsolation': _derive_physical_isolation(native, current),
            'cursorVisible': cursor_visible, 'virtualPosition': virtual_pos, 'provider': _state['provider'],
            'observation': 'hwnd-wgc-snapshot',
            'pendingGenerationCleanup': list(_state['pins']) if not sessions else [],
            'lastProblem': _state['problem']}


def _host_alive(host):
    if host is None or getattr(host, '_closed', False) or getattr(host, '_failure', None) is not None:
        return False
    child = getattr(host, '_child', None)
    return child is None or child.poll() is None


def _route_posted_only():
    return os.environ.get('WINHANDS_ROUTE', '').strip().lower() == 'posted'


def _posted_session(hwnd, pid, ticks, reason, process_wide=False):
    """process_wide: a rejected input left the DLL inert in the whole process (it stays loaded until the
    process exits), so every window of it takes the posted route; an attach refusal is only this window."""
    if process_wide:
        _state['posted_pids'].add((pid, ticks))
    _state.setdefault('fallbacks', {})[hwnd] = reason
    return PostedSession(hwnd, expected_pid=pid, expected_start_ticks=ticks, reason=reason)


def isolation_refused(error):
    """The target refused or never acknowledged arming the isolation filter: the posted route survives that. An
    explicit incompatibility (DirectInput, ...) still fails closed: posted messages would not reach it either."""
    return (isinstance(error, BackgroundRemoteError) and error.code not in ('paused', 'invalid_argument')
            and 'incompatible' not in str(error).lower())


def _attach_window(host, hwnd):
    """Own native lease first (robust private cursor/keyboard/focus); when the native host is missing or this
    window/process refuses it, the posted-message route keeps the window usable in the background."""
    _restore_if_minimized_bg(int(hwnd))
    pid, ticks = identify(int(hwnd))
    session = None
    pinned = False
    try:
        _pin(hwnd)
        pinned = True
        if host is None or not _host_alive(host) or _route_posted_only() or (pid, ticks) in _state['posted_pids']:
            why = ('native host unavailable' if host is None or not _host_alive(host) else
                   'WINHANDS_ROUTE=posted' if _route_posted_only() else 'native DLL already refused this process')
            return _posted_session(hwnd, pid, ticks, why)
        session = NativeSession(host, hwnd, expected_pid=pid, expected_start_ticks=ticks)
        try:
            attach_result = session.attach()
        except BackgroundRemoteError as error:  # the host refuses this window (shell dialogs, WinUI, inert DLL)
            session._closed = session._failed = True  # the host disposed the lease; a close would poison it
            session = None
            return _posted_session(hwnd, pid, ticks, f'native attach refused: {error}')
        try:
            _arm_stage_b(session, attach_result)
        except BackgroundRemoteError as error:
            if not isolation_refused(error):
                raise
            # The lease attached but the target refused its isolation filter (a modal dialog holds the input, or an
            # earlier rejection left the DLL inert in that process): stop the host like a mid-session rejection
            # and give the whole process the posted route instead of failing the activation.
            session._closed = session._failed = True
            session = None
            why = f'native isolation refused: {error}'
            _stop_native_host(why)
            return _posted_session(hwnd, pid, ticks, why, process_wide=True)
        if identify(int(hwnd)) != (pid, ticks) or not _check_pin(hwnd):
            raise RuntimeError('Target process or window generation changed during activation')
        return session
    except BaseException:
        if session is not None:
            try:
                session.close()
            except BaseException:
                pass
        if pinned or hwnd in _state['pins']:
            try:
                _unpin(hwnd)
            except BaseException:
                pass
        raise


_winui_cache = {}
_user32.GetClassNameW.argtypes, _user32.GetClassNameW.restype = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int), ctypes.c_int
_user32.EnumChildWindows.argtypes, _user32.EnumChildWindows.restype = (wintypes.HWND, ctypes.c_void_p, wintypes.LPARAM), wintypes.BOOL


def native_chords_unsafe(hwnd):
    """WinUI 3 / XAML-island hosts (Win11 Notepad, ...) never acknowledge native modifier chords: the DLL waits
    ~3 s, then turns inert in that process. Detect them up front so chords take the posted route at once."""
    hwnd = int(hwnd)
    if hwnd in _winui_cache:
        return _winui_cache[hwnd]
    found = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def each(h, _):
        buf = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(h, buf, 64)
        if buf.value.startswith(('Microsoft.UI.Content.DesktopChildSiteBridge', 'Windows.UI.Composition.DesktopWindowContentBridge')):
            found.append(h)
            return False
        return True
    _user32.EnumChildWindows(hwnd, proc(each), 0)
    _winui_cache[hwnd] = bool(found)
    return bool(found)


_user32.IsWindow.argtypes, _user32.IsWindow.restype = (wintypes.HWND,), wintypes.BOOL
_user32.GetWindow.argtypes, _user32.GetWindow.restype = (wintypes.HWND, wintypes.UINT), wintypes.HWND


def _window_exists(hwnd):
    return bool(_user32.IsWindow(hwnd))


def prune_closed():
    """Drop leases whose window closed (a file dialog after Open/Enter) and fall back to its owner, else to the
    most recent live target, so the next action does not hit a dead window."""
    with _lifecycle:
        sessions = _state['sessions']
        dead = [h for h in sessions if not _window_exists(int(h))]
        if not dead:
            return False
        cur = _state['current']
        owner = None
        for h in dead:
            session = sessions.pop(h)
            try:
                if getattr(session, 'route', 'native') == 'posted':
                    session.close()
                else:
                    session._closed = session._failed = True  # its window is gone: the host drops the lease
            except Exception:
                pass
            try:
                _unpin(h)
            except Exception:
                _state['pins'].pop(h, None)
            _state['needs_observation'].discard(h)
        if cur in dead:
            live = list(sessions)
            owners = [str(o) for o in (_state.get('owners', {}).get(cur),) if o]
            owner = next((o for o in owners if o in sessions), None)
            _state['current'] = owner or (live[-1] if live else None)
            if _state['current']:
                _sync_window_overlay('thinking')
        return True


def _stop_native_host(reason, failed=None):
    """Stop the own native host (owner death disarms the DLL in every target, so an inert DLL's isolation filter
    stops swallowing the user's keys) and move every native lease to the posted route. `failed` is the lease the
    target refused: its whole process takes the posted route. Returns the keys/buttons still held on it."""
    host = _state['host']
    if host is not None:
        try:
            host._poison(f'native input rejected; posted route takes over: {reason}')
        except Exception:
            pass
        _state['host'], _state['leftover'] = None, host
        time.sleep(0.15)  # the DLL notices its owner died on its 100 ms timer
    from .background_actions import _held
    replay = []
    for h, old in list(_state['sessions'].items()):
        if getattr(old, 'route', 'native') == 'posted':
            continue
        old._closed = old._failed = True  # its host is gone: nothing left to close
        is_failed = old is failed
        new = _posted_session(h, old.identity.target_pid, old.identity.start_ticks,
                              f'native input rejected: {reason}' if is_failed else 'native host stopped after another target failed',
                              process_wide=is_failed)
        new._epoch = getattr(old, '_epoch', 0)
        _state['sessions'][h] = new
        held = _held.pop(old.identity.session, [])
        if is_failed:
            replay = held
        elif held:
            for method, ident in held:  # never leave another target's keys down
                try:
                    new.request('key' if method == 'key' else 'button',
                                {'vkey': ident, 'action': 'up'} if method == 'key' else {'button': ident, 'action': 'up'})
                except Exception:
                    pass
    return replay


def degrade_to_posted(session, reason):
    """A native input was rejected mid-session. The DLL then stays loaded and inert in that process, and its
    physical-isolation filter would keep swallowing every key (the user's too) until its owner dies: stop the own
    native host (owner death disarms the DLL in every target), move every lease to the posted-message route,
    and replay the keys/buttons still held on the failed one."""
    hwnd = session.identity.target_hwnd
    with _lifecycle:
        cur = _state['sessions'].get(hwnd)
        if cur is not None and cur is not session and getattr(cur, 'route', None) == 'posted':
            return cur
        replay = _stop_native_host(reason, failed=session)
        posted = _state['sessions'][hwnd]
        for method, ident in replay:
            if method == 'key':
                posted.request('key', {'vkey': ident, 'action': 'down'})
            elif method == 'button':
                posted.request('button', {'button': ident, 'action': 'down'})
        if replay:
            from .background_actions import _held
            _held[posted.identity.session] = list(replay)
        _state['problem'] = None
        return posted


def _clear_server_done():
    srv = sys.modules.get('winhands.server')
    if srv is not None and isinstance(getattr(srv, 'state', None), dict):
        srv.state['done'] = False


PAUSE_FALLBACKS = ('Ctrl+Shift+P', 'Ctrl+Alt+P', 'Ctrl+Shift+F12')


def _start_fallback_hotkey():
    """Register the first free fallback pause hotkey; returns its label, or None when all are taken."""
    for spec in PAUSE_FALLBACKS:
        vk, mods, label = parse_hotkey(spec)
        hotkey = PauseHotkey(_toggle, vk, mods)
        try:
            hotkey.start()
        except HotkeyConflict:
            continue
        _state['hotkey'], _state['hotkey_label'] = hotkey, label
        return label
    return None


def input_mode(mode, targets=None):
    """'background' authorizes the given windows and starts the session; 'normal' closes it and restores
    WinHands' normal desktop helpers once the own native host is verified gone."""
    with _lifecycle:
        if mode == 'normal':
            _teardown()
            leftover = _state['leftover']
            if leftover is not None and leftover._child.poll() is None:
                _state['problem'] = 'Own native host still running after cleanup; staying disarmed'
                raise RuntimeError(_state['problem'])
            _state['leftover'] = None
            if _state['pins']:
                raise RuntimeError(f'Own generation property cleanup unconfirmed: {_state["pins"]}')
            input_policy._enter_normal()
            return input_status()
        if mode != 'background':
            raise ValueError("input_mode takes 'background' or 'normal'")
        if _state['sessions']:
            raise RuntimeError('Background session already active; input_close() first')
        if isinstance(targets, (str, bytes)):
            raise ValueError('targets must be a list of window handles')
        hwnds = [_hwnd(t) for t in targets or []]
        if not hwnds or len(set(hwnds)) != len(hwnds):
            raise ValueError('targets must list one or more distinct window handles')
        executable = os.environ.get('WINHANDS_NATIVE_HOST')
        from . import inputs
        if inputs.held:
            raise RuntimeError('Own physical inputs are still held; release_all() in normal mode before activation')
        if _state['pins'] or _state['leftover'] is not None and _state['leftover']._child.poll() is None:
            raise RuntimeError('Previous background cleanup unconfirmed; input_close() before activation')
        hotkey_spec = (os.environ.get('WINHANDS_PAUSE_HOTKEY') or '').strip()
        hotkey_args = ()
        hotkey_label = 'Ctrl+P'
        if hotkey_spec:
            vk, mods, hotkey_label = parse_hotkey(hotkey_spec)
            hotkey_args = (vk, mods)
        _hide_normal_overlay()
        input_policy._enter_background()  # quarantine desktop helpers before anything touches a target
        try:
            _state['hotkey_label'] = hotkey_label
            _state['hotkey'] = PauseHotkey(_toggle, *hotkey_args)
            try:
                _state['hotkey'].start()  # a taken combination is declared before any lease exists
            except HotkeyConflict as err:
                # Another winhands (another AI client) already holds Ctrl+P: take the next free fallback rather
                # than refusing to work; the state line names the key in use.
                taken = None if hotkey_spec else _start_fallback_hotkey()
                if taken is None:
                    hint = _describe_owner_conflict()
                    if hint:
                        raise HotkeyConflict(f'{err}{hint}') from err
                    raise
            _state['host'] = None
            if executable and not _route_posted_only():
                try:
                    _state['host'] = NativeHost(executable)
                except Exception as error:  # blocked/missing exe: every target takes the posted route
                    _state['problem'] = f'native host unavailable: {type(error).__name__}: {error}'
            for hwnd in hwnds:
                _state['sessions'][hwnd] = _attach_window(_state['host'], hwnd)
        except BaseException as error:
            problem = f'Activation failed: {type(error).__name__}: {error}'
            try:
                _teardown()
            finally:
                _state['problem'] = problem
            raise
        _state.update(current=hwnds[0], problem=None)
        _write_owner()
        _clear_server_done()
        for hwnd in hwnds:
            _keep_behind_foreground(hwnd)
        _sync_window_overlay('thinking')
        return input_status()


def input_target(hwnd):
    """Switch the current target among the authorized windows."""
    with _lifecycle:
        hwnd = _hwnd(hwnd)
        if hwnd not in _state['sessions']:
            raise ValueError(f'Window {hwnd} is not an authorized background target')
        from .background_actions import _held
        if hwnd != _state['current'] and any(_held.values()):
            raise RuntimeError('Virtual inputs are held; release_all() or pause before switching targets')
        _state['current'] = hwnd
        _keep_behind_foreground(hwnd)
        _sync_window_overlay('thinking')
        return input_status()


def adopt_target(hwnd):
    """Authorize a new window in the active background session, or switch to it if already authorized."""
    with _lifecycle:
        hwnd = _hwnd(hwnd)
        if input_policy.is_normal() or not _state['sessions']:
            raise input_policy.BackgroundBlockedError('No active background session; input_mode("background", ...) first')
        if hwnd in _state['sessions']:
            return input_target(hwnd)
        host = _state['host']
        if not any(s.state == 'ACTIVE' for s in _state['sessions'].values()):
            raise input_policy.BackgroundBlockedError('No active live background session; cannot adopt target')
        from .background_actions import _held
        if any(_held.values()):
            raise RuntimeError('Virtual inputs are held; release_all() or pause before switching targets')
        try:
            session = _attach_window(host, hwnd)
        except BaseException as error:
            _state['problem'] = f'Adoption failed: {type(error).__name__}: {error}'
            raise
        prev = _state['current']
        _state['sessions'][hwnd] = session
        _state.setdefault('owners', {})[hwnd] = prev
        _state['current'] = hwnd
        _state['problem'] = None
        _write_owner()
        _clear_server_done()
        _keep_behind_foreground(hwnd)
        _sync_window_overlay('thinking')
        return input_status()


def input_pause(paused=True):
    """Pause (True) or resume (False) every target; after resuming, observe again before acting.
    A pause the user made with Ctrl+P can only be resumed by the user."""
    with _pause_lock:
        if paused:
            _state['paused_by'] = _state['paused_by'] or 'ai'
            result = {'acks': _pause_all()}
        elif _state['paused_by'] == 'user':
            raise PermissionError('Paused by the user with Ctrl+P; only the user resumes')
        else:
            result = {'results': _resume_all(), 'observeBeforeActing': True}
        return {**input_status(), **result}


def input_close():
    """Release every lease and the hotkey; stays disarmed until input_mode('normal')."""
    with _lifecycle:
        if _teardown():
            raise RuntimeError(f'Cleanup unconfirmed: {_state["problem"]}')
        return {'closed': True, **input_status()}


def set_provider(provider):
    """Set the active AI provider identifier and sync overlay and native cursor themes."""
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError('provider must be a non-empty string')
    clean = _normalize_provider(provider)
    _state['provider'] = clean
    try:
        win_ov = _window_overlay()
        if win_ov is not None:
            win_ov.set_provider(clean)
    except Exception:
        pass
    for session in list(_state['sessions'].values()):
        if (session.state != 'ACTIVE' or getattr(session, '_failed', False)
                or getattr(session, '_closed', False) or not getattr(session, '_attached', True)):
            continue
        _sync_cursor_theme(session, clean)
    return input_status()


HELPERS = ('input_mode', 'input_target', 'input_status', 'input_pause', 'input_close', 'set_provider')

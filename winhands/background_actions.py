"""Bounded native input into the authorized HWND; never physical input or focus fallback."""
import ctypes
import json
import math
import time
from contextlib import contextmanager
from ctypes import wintypes as W

from . import background_mode as mode, input_policy
from .background import BackgroundActionInterrupted, BackgroundPaused, BackgroundProtocolError, BackgroundRemoteError

_u32 = ctypes.WinDLL('user32', use_last_error=True)
_u32.GetWindowThreadProcessId.argtypes = (W.HWND, ctypes.POINTER(W.DWORD))
_u32.GetKeyboardLayout.argtypes, _u32.GetKeyboardLayout.restype = (W.DWORD,), W.HANDLE
_u32.MapVirtualKeyExW.argtypes, _u32.MapVirtualKeyExW.restype = (W.UINT, W.UINT, W.HANDLE), W.UINT
_u32.IsIconic.argtypes, _u32.IsIconic.restype = (W.HWND,), W.BOOL
_held = {}  # session GUID -> ordered (method, identifier) pairs, separate from physical inputs.held
_last_action = [0.0]
_last_point = [None]  # screen point of the latest virtual move: where the drawn cursor clicks  # monotonic timestamp of latest virtual input send (never touches physical inputs.last)


def _ensure_not_minimized_bg(hwnd):
    """Restore only if minimized; never spam HWND_BOTTOM on every action when already in background."""
    try:
        if _u32.IsIconic(int(hwnd)):
            from .background_capture import _keep_background
            _keep_background(int(hwnd))
    except Exception:
        pass


def _validate(session):
    identity = session.identity
    hwnd = identity.target_hwnd
    if mode.identify(int(hwnd)) != (identity.target_pid, identity.start_ticks) or not mode._check_pin(hwnd):
        raise BackgroundProtocolError('Target process or window generation changed; input blocked')


def _ready(session):
    from . import inputs
    if inputs.check:
        inputs.check()
    if session.state != 'ACTIVE':
        raise BackgroundPaused(f'Native session is {session.state}; action not sent')
    if session.identity.target_hwnd in mode._state['needs_observation']:
        raise input_policy.BackgroundBlockedError('Fresh pinned content observation required; use observe(mode="shot") or show() in a separate call')
    _validate(session)
    from .background_capture import check_observation
    check_observation(session)


@contextmanager
def _action():
    # Fix the target throughout a combo/drag; pause control deliberately skips this lock.
    with mode._lifecycle:
        mode.prune_closed()
        session = mode._state['sessions'].get(mode._state['current'])
        if input_policy.is_normal() or session is None:
            raise input_policy.BackgroundBlockedError('No authorized background target; action not sent')
        _ready(session)
        _ensure_not_minimized_bg(session.identity.target_hwnd)
        try:
            yield session
        except BaseException as error:
            mode._state['problem'] = f'{type(error).__name__}: {error}; no automatic retry'
            raise


def _live(session):
    """The session now serving this window: a native lease degraded mid-action was replaced by a posted one."""
    if getattr(session, '_failed', False):
        cur = mode._state['sessions'].get(session.identity.target_hwnd)
        if cur is not None and cur is not session:
            return cur
    return session


def _degradable(error):
    """Native delivery refused/timed out (WinUI chords, shell dialogs, DLL inert in that process); never a pause,
    a bad argument, or a changed target."""
    if isinstance(error, (BackgroundPaused, BackgroundActionInterrupted)):
        return False
    if isinstance(error, BackgroundRemoteError):
        return error.code not in ('paused', 'invalid_argument')
    return isinstance(error, BackgroundProtocolError) and 'generation changed' not in str(error)


def _send(session, method, params=None):
    session = _live(session)
    _ready(session)
    try:
        result = session.request(method, params)
    except Exception as error:
        if getattr(session, 'route', 'native') == 'posted' or method == 'input_status' or not _degradable(error):
            raise
        session = mode.degrade_to_posted(session, f'{type(error).__name__}: {error}')
        result = session.request(method, params)
    if method != 'input_status':
        _last_action[0] = time.monotonic()
    if method == 'move':
        _last_point[0] = (params['x'], params['y'])
        mode.mark(params['x'], params['y'])
    elif method == 'button' and params.get('action') == 'down' and _last_point[0] is not None:
        mode.mark(*_last_point[0], click=True)
    if method in ('key', 'button'):
        key = (method, params['vkey'] if method == 'key' else params['button'])
        held = _held.setdefault(session.identity.session, [])
        if params['action'] == 'down' and key not in held:
            held.append(key)
        elif params['action'] == 'up' and key in held:
            held.remove(key)
    return result


def _number(value, name, low=0, high=60):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'{name} must be finite and between {low} and {high}')
    return value


def _count(value, name, maximum=100):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f'{name} must be an integer between 1 and {maximum}')
    return value


def _point(x, y):
    return {'x': round(_number(x, 'x', -32767, 32767)), 'y': round(_number(y, 'y', -32767, 32767))}


def _wait(session, seconds):
    end = time.monotonic() + _number(seconds, 'duration')
    while True:
        _ready(session)
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(.02, left))


def _vkey(session, key):
    from .inputs import SCAN
    scan = key if type(key) is int else SCAN.get(key.lower()) if isinstance(key, str) else None
    if scan is None or not (1 <= scan <= 0x7F or 0xE001 <= scan <= 0xE07F):
        raise ValueError(f'Unsupported background key {key!r}; use Unicode type for text')
    _validate(session)
    pid = W.DWORD()
    thread = _u32.GetWindowThreadProcessId(int(session.identity.target_hwnd), ctypes.byref(pid))
    layout = _u32.GetKeyboardLayout(thread) if thread and pid.value == session.identity.target_pid else None
    vk = _u32.MapVirtualKeyExW(scan, 3, layout) if layout else 0  # MAPVK_VSC_TO_VK_EX, target thread layout
    if not 1 <= vk <= 254:
        raise ValueError(f'Background key {key!r} is not translatable in the target keyboard layout')
    return vk


def _is_extended_key(key):
    from .inputs import SCAN
    scan = key if type(key) is int else SCAN.get(key.lower()) if isinstance(key, str) else None
    return bool(scan is not None and scan > 0xFF)


def _key_params(vk, action, extended=False):
    params = {'vkey': vk, 'action': action}
    if extended:
        params['extended'] = True
    return params


def _up(session, method, identifier, extended=False):
    # Pause owns release/reset. Never send a late up after its ACK or failed restoration.
    session = _live(session)
    if session.state != 'ACTIVE' or getattr(session, '_failed', False) or session.identity.target_hwnd in mode._state['needs_observation']:
        _held.pop(session.identity.session, None)
        return
    params = _key_params(identifier, 'up', extended) if method == 'key' else {'button': identifier, 'action': 'up'}
    _send(session, method, params)


_CHORD_MODS = {'ctrl', 'lctrl', 'rctrl', 'control', 'alt', 'lalt', 'ralt', 'altgr'}
_chord_helpers = {}  # hwnd -> PostedSession used for chords on a native lease (keeps its virtual focus)


def _is_chord(keys):
    return len(keys) > 1 and any(isinstance(k, str) and k.lower() in _CHORD_MODS for k in keys)


def _native_chord(session, specs, times, hold, gap):
    """Ctrl/Alt chords on a native lease: the own DLL never gets Ctrl/Alt key messages acknowledged by many apps
    (they turn into accelerators / menu handling), and a rejected input leaves it inert in that process. So the
    lease pauses (its hooks pass through and its isolation filter is off), the chord goes as posted messages
    with the target thread's keyboard state, and the lease resumes; the published observation stays valid."""
    from dataclasses import replace
    from . import background_capture
    from .posted import PostedSession
    hwnd = session.identity.target_hwnd
    helper = _chord_helpers.get(hwnd)
    if helper is None or helper.identity.target_pid != session.identity.target_pid:
        helper = _chord_helpers[hwnd] = PostedSession(hwnd, expected_pid=session.identity.target_pid,
                                                       expected_start_ticks=session.identity.start_ticks,
                                                       reason='chord on a native lease')
    snapshot = background_capture._published.get(session.identity.session)
    degraded = False
    with mode._pause_lock:
        session.pause()
        try:
            helper._state = 'ACTIVE'
            for index in range(times):
                pressed = []
                try:
                    for vk, ext in specs:
                        helper.request('key', {'vkey': vk, 'action': 'down', 'extended': ext})
                        pressed.append((vk, ext))
                    time.sleep(hold)
                finally:
                    for vk, ext in reversed(pressed):
                        helper.request('key', {'vkey': vk, 'action': 'up', 'extended': ext})
                if index + 1 < times:
                    time.sleep(gap)
            time.sleep(.05)  # the target drains the posted chord while the hooks still pass through
        finally:
            try:
                result = session.resume()
                mode._arm_stage_b(session, result)
            except Exception as error:
                # A chord that opens a modal dialog (Ctrl+S on a new file, Ctrl+O; Ctrl+A is "Abrir" in Spanish
                # Notepad) already landed, but the target then refuses the lease's isolation filter. Keep the
                # window usable on the posted route instead of failing the whole session.
                if not (_degradable(error) and 'incompatible' not in str(error).lower()):
                    raise
                mode.degrade_to_posted(session, f'after chord: {type(error).__name__}: {error}')
                degraded = True
    if degraded:  # the old lease's observation does not carry over; the posted session needs none to act
        _last_action[0] = time.monotonic()
        return
    if snapshot is not None:
        background_capture._published[session.identity.session] = replace(snapshot, epoch=session._epoch)
    _last_action[0] = time.monotonic()


def _press(session, keys, times, hold, gap):
    _count(times, 'times'); _number(hold, 'hold'); _number(gap, 'gap')
    session = _live(session)
    from .background import NativeSession
    if isinstance(session, NativeSession) and _is_chord(keys):
        return _native_chord(session, [(_vkey(session, key), _is_extended_key(key)) for key in keys], times, hold, gap)
    specs = [(_vkey(session, key), _is_extended_key(key)) for key in keys]
    for index in range(times):
        pressed = []
        try:
            for vk, ext in specs:
                _send(session, 'key', _key_params(vk, 'down', ext))
                pressed.append((vk, ext))
            _wait(session, hold)
        finally:
            for vk, ext in reversed(pressed):
                _up(session, 'key', vk, ext)
        if index + 1 < times:
            _wait(session, gap)


def press(spec, times=1, hold=.04, gap=.04):
    with _action() as session:
        _press(session, spec.split('+') if isinstance(spec, str) else [spec], times, hold, gap)


def key_down(k):
    with _action() as session:
        _send(session, 'key', _key_params(_vkey(session, k), 'down', _is_extended_key(k)))


def key_up(k):
    with _action() as session:
        _send(session, 'key', _key_params(_vkey(session, k), 'up', _is_extended_key(k)))


def hold(k, secs):
    with _action() as session:
        _number(secs, 'secs')
        vk, ext = _vkey(session, k), _is_extended_key(k)
        _send(session, 'key', _key_params(vk, 'down', ext))
        try:
            _wait(session, secs)
        finally:
            _up(session, 'key', vk, ext)


def text(s):
    value = s
    if not isinstance(value, str):
        raise ValueError('Background text must be a Unicode string (note: REPL type() sends text; use obj.__class__ or builtins.type(obj) to inspect types)')
    value.encode('utf-16-le')  # reject lone surrogates before sending any part
    if len(json.dumps(value, ensure_ascii=False).encode('utf8')) > 60000:
        raise ValueError('Background text exceeds one bounded request')
    with _action() as session:
        for index, part in enumerate(value.split('\n')):
            if index:
                _press(session, ['enter'], 1, .04, 0)
            if part:
                _send(session, 'text', {'text': part})


_MOD_TAGS = {
    'ctrl': 'ctrl', 'control': 'ctrl', 'lctrl': 'lctrl', 'rctrl': 'rctrl',
    'alt': 'alt', 'lalt': 'lalt', 'ralt': 'ralt', 'altgr': 'altgr',
    'shift': 'shift', 'lshift': 'lshift', 'rshift': 'rshift',
}
_MOD_CANON = {
    'ctrl': 'ctrl', 'lctrl': 'ctrl', 'rctrl': 'ctrl',
    'alt': 'alt', 'lalt': 'alt', 'ralt': 'alt', 'altgr': 'alt',
    'shift': 'shift', 'lshift': 'shift', 'rshift': 'shift',
}
_KEY_ALIASES = {'bs': 'backspace', 'bksp': 'backspace'}
_OS_BLOCKED_KEYS = {'win', 'lwin', 'rwin', 'apps', 'printscreen', 'prtsc', 'sleep', 'pause'}
_OS_BLOCKED_CHORDS = {
    frozenset(('ctrl', 'alt', 'del')),
    frozenset(('ctrl', 'alt', 'delete')),
    frozenset(('alt', 'tab')),
    frozenset(('alt', 'shift', 'tab')),
    frozenset(('ctrl', 'esc')),
    frozenset(('ctrl', 'escape')),
    frozenset(('alt', 'esc')),
    frozenset(('alt', 'escape')),
    frozenset(('ctrl', 'alt', 'esc')),
    frozenset(('ctrl', 'alt', 'escape')),
    frozenset(('ctrl', 'shift', 'esc')),
    frozenset(('ctrl', 'shift', 'escape')),
}


def _check_os_chord(combo):
    canon = frozenset(_MOD_CANON.get(k, k) for k in combo)
    if any(k in _OS_BLOCKED_KEYS for k in canon) or canon in _OS_BLOCKED_CHORDS:
        raise input_policy.BackgroundBlockedError(f'OS-level chord {"+".join(combo)!r} is blocked in background mode')


def _parse_type_keys(s):
    """Parse type_keys text and {TAG} chords into atomic background text/press operations."""
    from .inputs import SCAN
    if not isinstance(s, str):
        raise ValueError('Background type_keys input must be a Unicode string')
    if '\0' in s:
        raise ValueError('Background text cannot contain NUL characters')
    s.encode('utf-16-le')  # reject lone surrogates before sending any part
    if len(json.dumps(s, ensure_ascii=False).encode('utf8')) > 60000:
        raise ValueError('Background text exceeds one bounded request')
    ops, buf, mods, i = [], [], [], 0

    def flush():
        if buf:
            ops.append(('text', ''.join(buf)))
            buf.clear()

    while i < len(s):
        ch = s[i]
        if ch == '{':
            if s.startswith('{{}', i) or s.startswith('{}}', i):
                if mods:
                    raise ValueError('Cannot combine modifiers with escaped brace literal')
                buf.append(s[i + 1])
                i += 3
                continue
            end = s.find('}', i + 1)
            if end == -1:
                raise ValueError('Unclosed key tag in type_keys')
            raw_tag = s[i + 1:end]
            tag = raw_tag.lower()
            if not tag or any(c.isspace() for c in tag):
                raise ValueError(f'Invalid background key tag {{{raw_tag}}}')
            if tag in _OS_BLOCKED_KEYS:
                raise input_policy.BackgroundBlockedError(f'OS-level key {{{raw_tag}}} is blocked in background mode')
            if tag in _MOD_TAGS:
                flush()
                mods.append(_MOD_TAGS[tag])
                i = end + 1
                continue
            key_name = _KEY_ALIASES.get(tag, tag)
            if key_name not in SCAN:
                raise ValueError(f'Unsupported background key tag {{{raw_tag}}}')
            combo = mods + [key_name]
            mods.clear()
            _check_os_chord(combo)
            flush()
            ops.append(('press', combo))
            i = end + 1
            continue
        if ch in '\r\n':
            if ch == '\r' and i + 1 < len(s) and s[i + 1] == '\n':
                i += 1
            combo = (mods + ['enter']) if mods else ['enter']
            mods.clear()
            _check_os_chord(combo)
            flush()
            ops.append(('press', combo))
            i += 1
            continue
        if mods:
            key_name = 'space' if ch == ' ' else ch.lower()
            if key_name in _OS_BLOCKED_KEYS:
                raise input_policy.BackgroundBlockedError(f'OS-level key {ch!r} is blocked in background mode')
            if key_name not in SCAN:
                raise ValueError(f'Unsupported background modifier target {ch!r}')
            combo = mods + [key_name]
            mods.clear()
            _check_os_chord(combo)
            flush()
            ops.append(('press', combo))
            i += 1
            continue
        buf.append(ch)
        i += 1
    if mods:
        raise ValueError('Dangling modifier tag in type_keys')
    flush()
    return ops


def type_keys(s, gap=0.02):
    """Send text segments, special key tags, and safe key chords without touching physical input."""
    _number(gap, 'gap')
    ops = _parse_type_keys(s)
    hold_secs = min(.02, gap) if gap > 0 else 0
    with _action() as session:
        for index, (kind, payload) in enumerate(ops):
            if kind == 'text':
                _send(session, 'text', {'text': payload})
            else:
                _press(session, payload, 1, hold_secs, 0)
            if gap and index + 1 < len(ops):
                _wait(session, gap)


def move(x, y):
    point = _point(x, y)
    with _action() as session:
        _send(session, 'move', point)


def move_rel(dx, dy, steps=1, duration=0.0):
    """Move the virtual cursor relative to its current known position inside the pinned target."""
    dx_val = _number(dx, 'dx', -32767, 32767)
    dy_val = _number(dy, 'dy', -32767, 32767)
    if type(steps) is not int:
        raise ValueError('steps must be an integer')
    steps = _count(max(1, steps), 'steps', 1000)
    dur = _number(duration, 'duration', 0, 60)
    sx = [round(dx_val * (i + 1) / steps) - round(dx_val * i / steps) for i in range(steps)]
    sy = [round(dy_val * (i + 1) / steps) - round(dy_val * i / steps) for i in range(steps)]
    with _action() as session:
        position = _send(session, 'input_status').get('virtualPosition')
        if not isinstance(position, dict) or any(type(position.get(axis)) is not int for axis in ('x', 'y')):
            raise BackgroundProtocolError('Virtual cursor position unknown; move explicitly first')
        cx, cy = position['x'], position['y']
        for a, b in zip(sx, sy):
            cx += a
            cy += b
            _send(session, 'move', _point(cx, cy))
            if dur:
                _wait(session, dur / steps)


def _button(button):
    if button not in ('left', 'right', 'middle'):
        raise ValueError('Background button must be left, right or middle')
    return button


def mouse_down(btn='left'):
    with _action() as session:
        _send(session, 'button', {'button': _button(btn), 'action': 'down'})


def mouse_up(btn='left'):
    with _action() as session:
        _send(session, 'button', {'button': _button(btn), 'action': 'up'})


def click_at(x, y, btn='left', count=1, hold=.03):
    point = _point(x, y); _button(btn); _count(count, 'count'); _number(hold, 'hold')
    with _action() as session:
        _send(session, 'move', point)
        for index in range(count):
            _send(session, 'button', {'button': btn, 'action': 'down'})
            try:
                _wait(session, hold)
            finally:
                _up(session, 'button', btn)
            if index + 1 < count:
                _wait(session, .05)


def wheel(clicks):
    if type(clicks) is not int or not -100 <= clicks <= 100:
        raise ValueError('Background wheel clicks must be an integer between -100 and 100')
    with _action() as session:
        _send(session, 'scroll', {'delta': clicks * 120, 'horizontal': False})


def drag(path, btn='left', duration=.3, max_step=8):
    from .inputs import interpolate
    if not isinstance(path, (list, tuple)) or not 2 <= len(path) <= 1000:
        raise ValueError('Background drag needs 2 to 1000 screen points')
    points = [_point(*point) for point in path]
    _button(btn); _number(duration, 'duration'); _number(max_step, 'max_step', 1, 32767)
    steps = sum(max(1, int(max(abs(b['x'] - a['x']), abs(b['y'] - a['y'])) // max_step) + 1)
                for a, b in zip(points, points[1:]))
    if steps > 9999:
        raise ValueError('Background drag exceeds 10000 steps')
    points = interpolate([(p['x'], p['y']) for p in points], max_step)
    with _action() as session:
        _send(session, 'move', _point(*points[0]))
        _send(session, 'button', {'button': btn, 'action': 'down'})
        try:
            for point in points[1:]:
                _send(session, 'move', _point(*point))
                _wait(session, duration / (len(points) - 1))
        finally:
            _up(session, 'button', btn)


def release_all():
    with _action() as session:
        for method, identifier in reversed(_held.get(session.identity.session, [])[:]):
            _up(session, method, identifier)


def cursor():
    with _action() as session:
        position = _send(session, 'input_status').get('virtualPosition')
        if not isinstance(position, dict) or any(type(position.get(axis)) is not int for axis in ('x', 'y')):
            raise BackgroundProtocolError('Virtual cursor position unknown; move explicitly first')
        return position['x'], position['y']

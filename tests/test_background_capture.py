"""Pinned frame publication and stale-coordinate behavior; no desktop or real capture."""
from types import SimpleNamespace
import json
import subprocess

import pytest
from PIL import Image

from winhands import background_mode as mode, background_actions, input_policy, inputs, server, vision, uia
from winhands.background_capture import _read_pixels


def forbidden(*args, **kwargs):
    pytest.fail('Desktop/foreground/UIA fallback escaped pinned capture')


@pytest.fixture
def captured(monkeypatch):
    from winhands import background_capture as capture
    calls = []
    identity = SimpleNamespace(session='a' * 32, target_hwnd='123', target_pid=456, start_ticks='789')
    session = SimpleNamespace(identity=identity, state='ACTIVE', _epoch=1)
    session.request = lambda method, params=None: (calls.append((method, params)), {})[1]
    monkeypatch.setattr(mode, '_state', {**mode._state, 'host': None, 'sessions': {'123': session},
        'current': '123', 'pins': {'123': 'own-generation'}, 'needs_observation': {'123'}})
    monkeypatch.setattr(background_actions, '_validate', lambda s: None)
    geometry = capture.Geometry((100, 200, 120, 220), (100, 200, 120, 220), (102, 204, 118, 218), 144)
    monkeypatch.setattr(capture, '_geometry', lambda hwnd: geometry)
    monkeypatch.setattr(capture, '_read_pixels', lambda hwnd, check: (Image.new('RGB', (20, 20), 'red'), 55))
    monkeypatch.setattr(capture, '_published', {})
    monkeypatch.setattr(capture, '_pending', [])
    monkeypatch.setattr(vision, 'pending', [])
    monkeypatch.setattr(vision, 'SHOTS', {})
    monkeypatch.setattr(vision, '_screen', forbidden)
    monkeypatch.setattr(vision, 'grab_window', forbidden)
    monkeypatch.setattr(inputs, 'check', None)
    monkeypatch.setattr(server.memory, 'load_skills', lambda ns: [])
    desk = object.__new__(uia.Desk)
    desk.confirmed = False
    monkeypatch.setattr(desk, 'resolve', forbidden)
    monkeypatch.setattr(desk, 'observe', forbidden)
    monkeypatch.setattr(server, 'state', {**server.state, 'desk': desk, 'overlay': None,
        'ns': None, 'skills_loaded': []})
    monkeypatch.setattr(server.HOOKS, 'start', lambda: None)
    monkeypatch.setattr(server.HOOKS, 'stop', lambda: None)
    monkeypatch.setattr(mode, 'input_close', lambda: input_policy._disarm())
    def pause(paused=True):
        assert paused
        mode._state['needs_observation'].add('123')
        session.state = 'PAUSED'
        return {}
    monkeypatch.setattr(mode, 'input_pause', pause)
    input_policy._enter_background()
    yield session, calls, geometry, capture
    input_policy._enter_normal()


def test_background_observe_publishes_current_epoch_frame_then_allows_pinned_input(captured):
    session, calls, _, _ = captured
    result = server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert len(result) == 2 and isinstance(result[-1], server.Image)
    assert not mode.input_status()['needsObservation']
    inputs.move(110, 210)
    assert calls == [('move', {'x': 110, 'y': 210})]


def test_show_cannot_enable_input_until_successful_run_response(captured):
    result = server._exec('show()', False)
    assert 'ERROR:' not in result[0] and isinstance(result[-1], server.Image)
    assert "background ACTIVE" in result[0] and "needs observe" not in result[0]
    assert not mode.input_status()['needsObservation']
    inputs.move(110, 210)
    assert captured[1] == [('move', {'x': 110, 'y': 210})]


def test_show_then_move_same_batch_keeps_observation_gate(captured):
    result = server._exec('show(); move(110, 210)', False)
    assert 'observation' in result[0] and 'ERROR:' in result[0]
    assert captured[1] == [] and mode.input_status()['needsObservation']


def test_new_show_requires_publication_even_after_an_earlier_observation(captured):
    server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert not mode.input_status()['needsObservation']
    result = server._exec('show(); move(110, 210)', False)
    assert 'ERROR:' in result[0] and captured[1] == [] and mode.input_status()['needsObservation']


def test_image_coordinate_click_rejects_changed_dpi_before_sending(captured, monkeypatch):
    _, calls, geometry, capture = captured
    server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    shot = next(iter(vision.SHOTS.values()))
    monkeypatch.setattr(capture, '_geometry', lambda hwnd: capture.Geometry(
        geometry.window, geometry.frame, geometry.client, 192))
    with pytest.raises(capture.CaptureError, match='changed'):
        server._namespace(server.state['desk'])['click_xy'](10, 10, shot=shot.id)
    assert calls == [] and mode.input_status()['needsObservation']


def test_frame_arriving_across_pause_epoch_is_never_published(captured, monkeypatch):
    session, calls, _, capture = captured
    def delayed(hwnd, check):
        session._epoch += 1
        return Image.new('RGB', (20, 20)), 56
    monkeypatch.setattr(capture, '_read_pixels', delayed)
    with pytest.raises(capture.CaptureError):
        server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert calls == [] and mode.input_status()['needsObservation'] and capture._published == {}


@pytest.mark.parametrize('failure', ['timeout', 'device lost', 'bad frame'])
def test_capture_failures_pause_and_never_use_desktop(captured, monkeypatch, failure):
    capture = captured[-1]
    monkeypatch.setattr(capture, '_read_pixels', lambda *args: (_ for _ in ()).throw(capture.CaptureError(failure)))
    with pytest.raises(capture.CaptureError):
        server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert captured[0].state == 'PAUSED' and mode.input_status()['needsObservation']


def test_black_successful_frame_is_not_desktop_fallback(captured, monkeypatch):
    capture = captured[-1]
    monkeypatch.setattr(capture, '_read_pixels', lambda *args: (Image.new('RGB', (20, 20), 'black'), 55))
    result = server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert isinstance(result[-1], server.Image) and not mode.input_status()['needsObservation']


@pytest.mark.parametrize('identity,marker', [((999, '789'), 1), ((456, '790'), 1), ((456, '789'), None)])
def test_child_ticket_rejects_process_or_generation_mismatch(captured, monkeypatch, identity, marker):
    capture = captured[-1]
    monkeypatch.setattr(mode, 'identify', lambda hwnd: identity)
    monkeypatch.setattr(capture, '_ticket_property', lambda hwnd, name: marker)
    ticket = {'hwnd': '123', 'pid': 456, 'start': '789', 'marker': 'WinHands.Background.' + 'a' * 32}
    with pytest.raises(capture.CaptureError, match='identity'):
        capture._validate_ticket(ticket)


def test_frame_size_mismatch_pauses_without_image_or_publication(captured, monkeypatch):
    capture = captured[-1]
    monkeypatch.setattr(capture, '_read_pixels', lambda *a: (Image.new('RGB', (19, 19)), 55))
    with pytest.raises(capture.CaptureError, match='size'):
        server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert mode.input_status()['needsObservation'] and capture._published == {} and not vision.pending


def test_foreign_and_unpublished_images_cannot_authorize_click(captured):
    capture = captured[-1]
    vision.SHOTS[1] = vision.Shot(1, (100, 200, 120, 220), 1, 0, (20, 20))
    with pytest.raises(capture.CaptureError, match='published'):
        server._namespace(server.state['desk'])['click_xy'](10, 10, shot=1)
    assert captured[1] == []


def test_child_timeout_stops_only_own_process_and_closes_pipe(captured, monkeypatch):
    capture = captured[-1]
    events = []
    child = SimpleNamespace(returncode=None, stdout=SimpleNamespace(close=lambda: events.append('pipe-closed')))
    child.poll = lambda: child.returncode
    child.kill = lambda: (events.append('killed'), setattr(child, 'returncode', 1))
    child.wait = lambda timeout: events.append('waited')
    child.communicate = lambda **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired('own-child', .02))
    monkeypatch.setattr(capture.subprocess, 'Popen', lambda *a, **kw: child)
    monkeypatch.setattr(capture, 'TIMEOUT', .01)
    with pytest.raises(capture.CaptureError, match='timeout'):
        _read_pixels(123, lambda: None)
    assert events == ['killed', 'waited', 'pipe-closed']


def test_child_ticket_sent_once_and_exact_bgra_frame_decoded(captured, monkeypatch):
    capture = captured[-1]
    sent = []
    child = SimpleNamespace(returncode=None, stdout=SimpleNamespace(close=lambda: None))
    def communicate(input, timeout):
        sent.append(input)
        if len(sent) == 1:
            raise subprocess.TimeoutExpired('own-child', .02)
        child.returncode = 0
        return b'{"width":1,"height":1,"frameTime":5}\n' + bytes([0, 0, 255, 255]), None
    child.communicate, child.poll, child.wait = communicate, lambda: child.returncode, lambda timeout: 0
    monkeypatch.setattr(capture.subprocess, 'Popen', lambda *a, **kw: child)
    image, frame = _read_pixels(123, lambda: None)
    assert frame == 5 and image.getpixel((0, 0)) == (255, 0, 0)
    assert json.loads(sent[0]) == {'hwnd': '123', 'pid': 456, 'start': '789', 'marker': 'own-generation'}
    assert sent[1] is None


def test_failed_image_response_does_not_commit_observation(captured, monkeypatch):
    monkeypatch.setattr(server, 'Image', lambda *a, **kw: (_ for _ in ()).throw(ValueError('image publication failed')))
    with pytest.raises(ValueError, match='publication failed'):
        server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    assert mode.input_status()['needsObservation'] and captured[-1]._published == {}


def test_image_click_uses_published_screen_mapping(captured, monkeypatch):
    server._observe(None, 'shot', None, False, False, 4, .25, 1280)
    shot = next(iter(vision.SHOTS.values()))
    monkeypatch.setattr(inputs, 'click_at', lambda *a: captured[1].append(a))
    assert server._namespace(server.state['desk'])['click_xy'](10, 10, shot=shot.id) == (110, 210)
    assert captured[1] == [(110, 210, 'left', 1)]


def test_background_capture_timeout_is_five_seconds(captured):
    capture = captured[-1]
    assert capture.TIMEOUT == 5.0


def test_save_template_uses_bg_capture_and_blocks_disarmed(captured, tmp_path, monkeypatch):
    monkeypatch.setattr(vision, 'HOME', str(tmp_path))
    monkeypatch.setattr(vision, 'grab_img', forbidden)
    crop = Image.new('RGB', (10, 10), 'green')
    seen = []
    monkeypatch.setattr(vision, '_bg_capture', lambda region=None: (seen.append(region), (crop, (100, 200, 110, 210)))[1])
    path = vision.save_template('btn', (100, 200, 110, 210))
    assert seen == [(100, 200, 110, 210)]
    assert Image.open(path).getpixel((0, 0)) == (0, 128, 0)

    input_policy._disarm()
    monkeypatch.setattr(vision, '_bg_capture', lambda region=None: None)
    with pytest.raises(input_policy.BackgroundBlockedError):
        vision.save_template('blocked', (100, 200, 110, 210))
    assert not (tmp_path / 'templates' / 'blocked.png').exists()


def test_keep_background_uses_hwnd_bottom_and_worker_falls_back_to_printwindow(captured, monkeypatch):
    import ctypes
    capture = captured[-1]
    assert capture.WGC_FIRST_FRAME_TIMEOUT == 1.0 and capture.TIMEOUT == 5.0

    swp_calls = []
    iconic = [False]

    fake_u32 = SimpleNamespace()
    fake_u32.GetForegroundWindow = lambda: 555
    fake_u32.IsIconic = lambda h: iconic[0]
    fake_u32.ShowWindow = lambda h, cmd: swp_calls.append(('show', h, cmd)) or True
    fake_u32.SetWindowPos = lambda h, after, x, y, cx, cy, flags: swp_calls.append(('swp', h, after)) or True

    monkeypatch.setattr(capture.ctypes, 'WinDLL', lambda name, **kw: fake_u32 if name == 'user32' else ctypes.WinDLL(name))
    capture._keep_background(123)
    assert swp_calls == [('swp', 123, 1)]
    swp_calls.clear()
    iconic[0] = True
    capture._keep_background(123)
    assert swp_calls == [('show', 123, 4), ('swp', 123, 1)]

    # _worker falls back to _print_window_read on WGC timeout when visible & valid ticket, and blocks when closed/minimized
    ticket = {'hwnd': '123', 'pid': 456, 'start': '789', 'marker': 'own-generation'}
    monkeypatch.setattr(capture, '_validate_ticket', lambda t: 123)
    monkeypatch.setattr(capture, '_keep_background', lambda h: None)
    monkeypatch.setattr(capture, '_wgc_read', lambda h, t: (_ for _ in ()).throw(capture.CaptureError('WGC target closed or frame timed out')))
    monkeypatch.setattr(capture, '_is_window_visible_open', lambda h: True)
    pw_calls = []
    monkeypatch.setattr(capture, '_print_window_read', lambda h, t: (pw_calls.append((h, t)), ({'width': 1, 'height': 1, 'frameTime': 9}, b'\x00\x00\xff\x00'))[1])
    hdr, raw = capture._worker(ticket)
    assert hdr == {'width': 1, 'height': 1, 'frameTime': 9} and pw_calls == [(123, ticket)]

    # Closed / minimized window must NOT fall back to PrintWindow
    pw_calls.clear()
    monkeypatch.setattr(capture, '_is_window_visible_open', lambda h: False)
    with pytest.raises(capture.CaptureError, match='timed out'):
        capture._worker(ticket)
    assert pw_calls == []


def test_print_window_read_crops_to_frame_checks_ticket_twice_and_rejects_black(monkeypatch):
    import ctypes
    from winhands import background_capture as capture

    events = []
    ticket_checks = []
    monkeypatch.setattr(capture, '_validate_ticket', lambda t: (ticket_checks.append('check'), 123)[1])

    # Window rect (100, 200, 112, 210) -> 12x10; DWM frame (101, 200, 111, 209) -> 10x9 inside window
    pixel_fill = [bytes([30, 20, 10, 0]) * (12 * 10)]  # BGRX -> RGB (10, 20, 30)

    def _ns(**funcs):
        return SimpleNamespace(**funcs)

    def _get_win_rect(h, rptr):
        r = ctypes.cast(rptr, ctypes.POINTER(capture.W.RECT)).contents
        r.left, r.top, r.right, r.bottom = 100, 200, 112, 210
        return True

    def _get_frame_attr(h, attr, fptr, sz):
        r = ctypes.cast(fptr, ctypes.POINTER(capture.W.RECT)).contents
        r.left, r.top, r.right, r.bottom = 101, 200, 111, 209
        return 0

    def _get_dibits(mdc, bmp, start, lines, buf, bi, usage):
        ctypes.memmove(buf, pixel_fill[0], len(pixel_fill[0]))
        return lines

    fake_u = _ns(
        SetThreadDpiAwarenessContext=lambda ctx: 77,
        IsWindowVisible=lambda h: True,
        IsIconic=lambda h: False,
        GetWindowRect=_get_win_rect,
        GetWindowDC=lambda h: (assert_h(h), events.append(('get_wdc', h)), 1001)[2],
        GetDC=lambda h: pytest.fail('Desktop GetDC must never be called'),
        ReleaseDC=lambda h, dc: (events.append(('release_dc', h, dc)), 1)[1],
        PrintWindow=lambda h, mdc, flags: (events.append(('print_window', h, mdc, flags)), True)[1],
    )

    def assert_h(h):
        assert h == 123

    fake_g = _ns(
        CreateCompatibleDC=lambda dc: 2001,
        CreateCompatibleBitmap=lambda dc, w, h: (events.append(('bmp', w, h)), 3001)[1],
        SelectObject=lambda mdc, obj: 3000,
        DeleteObject=lambda obj: (events.append(('del_obj', obj)), True)[1],
        DeleteDC=lambda dc: (events.append(('del_dc', dc)), True)[1],
        GetDIBits=_get_dibits,
    )
    fake_d = _ns(DwmGetWindowAttribute=_get_frame_attr)
    monkeypatch.setattr(capture.ctypes, 'WinDLL', lambda name, **kw: {'user32': fake_u, 'gdi32': fake_g, 'dwmapi': fake_d}[name])

    ticket = {'hwnd': '123', 'pid': 456, 'start': '789', 'marker': 'own-generation'}
    hdr, raw = capture._print_window_read(123, ticket)
    assert ticket_checks == ['check', 'check']
    assert ('print_window', 123, 2001, 2) in events
    assert ('bmp', 12, 10) in events
    assert ('del_obj', 3001) in events and ('del_dc', 2001) in events and ('release_dc', 123, 1001) in events
    assert hdr['width'] == 10 and hdr['height'] == 9 and type(hdr['frameTime']) is int and hdr['frameTime'] > 0
    decoded = Image.frombytes('RGB', (10, 9), raw, 'raw', 'BGRX')
    assert decoded.getpixel((0, 0)) == (10, 20, 30)

    # All-black PrintWindow buffer raises CaptureError
    pixel_fill[0] = b'\x00' * (12 * 10 * 4)
    with pytest.raises(capture.CaptureError, match='empty black'):
        capture._print_window_read(123, ticket)


def test_run_timeout_inside_capture_propagates_without_pausing_session(captured, monkeypatch):
    session, _, _, capture = captured
    monkeypatch.setattr(capture, '_read_pixels', lambda *args: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        capture.grab_pinned()
    assert session.state == 'ACTIVE'
    with pytest.raises(TimeoutError):
        capture.shot()
    assert session.state == 'ACTIVE'


def test_persistent_capture_daemon_reuses_worker_and_resets_on_timeout(captured):
    import io, struct
    _, _, _, capture = captured
    spawns = []
    killed = []

    class FakeDaemonProc:
        def __init__(self, hang=False):
            self.returncode = None
            self.hang = hang
            self._out_r, self._out_w = io.BytesIO(), io.BytesIO()
            self.requests = []
            import queue as _q
            self._wire = _q.Queue()
            self.stdin = SimpleNamespace(
                write=self._on_write,
                flush=lambda: None,
                close=lambda: None,
            )
            self.stdout = SimpleNamespace(
                read=self._on_read,
                close=lambda: None,
            )

        def _on_write(self, data):
            self.requests.append(json.loads(data.decode('ascii').strip()))
            if not self.hang:
                hdr = json.dumps({'width': 2, 'height': 1, 'frameTime': 42}).encode('utf8')
                px = bytes([10, 20, 30, 255, 40, 50, 60, 255])  # BGRX -> RGB (30,20,10), (60,50,40)
                self._wire.put(struct.pack('>I', len(hdr)) + hdr + px)
            return len(data)

        def _on_read(self, n):
            chunk = self._wire.get()
            if not chunk:
                return b''
            if len(chunk) > n:
                rest = chunk[n:]
                # prepend remaining bytes back
                items = [rest]
                while not self._wire.empty():
                    items.append(self._wire.get_nowait())
                for it in items:
                    self._wire.put(it)
                return chunk[:n]
            return chunk

        def poll(self):
            return self.returncode

        def kill(self):
            killed.append(self)
            self.returncode = 1
            self._wire.put(b'')

        def wait(self, timeout=None):
            return self.returncode

    procs = [FakeDaemonProc(hang=False), FakeDaemonProc(hang=True), FakeDaemonProc(hang=False)]
    daemon = capture._CaptureDaemon(popen=lambda *a, **kw: (spawns.append(a[0]), procs.pop(0))[1])
    ticket = {'hwnd': '123', 'pid': 456, 'start': '789', 'marker': 'own-generation'}

    # Two consecutive captures reuse the exact same daemon process (1 spawn total)
    im1, t1 = daemon.capture(ticket, lambda: None, timeout=1.0)
    im2, t2 = daemon.capture(ticket, lambda: None, timeout=1.0)
    assert len(spawns) == 1 and '--daemon' in spawns[0]
    assert t1 == 42 and t2 == 42
    assert im1.getpixel((0, 0)) == (30, 20, 10) and im2.getpixel((1, 0)) == (60, 50, 40)

    # Force kill and verify timeout kills hung worker cleanly, then next capture respawns cleanly
    daemon.stop()
    assert len(killed) == 1
    with pytest.raises(capture.CaptureError, match='timeout'):
        daemon.capture(ticket, lambda: None, timeout=0.03)
    assert len(spawns) == 2 and len(killed) == 2

    im3, t3 = daemon.capture(ticket, lambda: None, timeout=1.0)
    assert len(spawns) == 3 and t3 == 42 and im3.getpixel((0, 0)) == (30, 20, 10)
    daemon.stop()


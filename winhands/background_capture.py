"""HWND-only WGC snapshots. A bounded child isolates native/GPU waits; no desktop fallback."""
import atexit
import ctypes
from ctypes import wintypes as W
from dataclasses import dataclass
import json
import os
import queue
import re
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
import uuid

from PIL import Image

MAX_PIXELS = 16_777_216
TIMEOUT = 5.0
WGC_FIRST_FRAME_TIMEOUT = 1.0
WGC_DAEMON_WAIT = 0.05
_REAL_POPEN = subprocess.Popen


class CaptureError(RuntimeError):
    """Pinned observation was not established; input must remain blocked."""


@dataclass(frozen=True)
class Geometry:
    window: tuple
    frame: tuple
    client: tuple
    dpi: int


@dataclass(frozen=True)
class Snapshot:
    identity: object
    marker: str
    epoch: int
    geometry: Geometry
    box: tuple
    size: tuple
    frame_time: int
    generation: str


_published = {}  # lease GUID -> latest published immutable snapshot
_pending = []    # snapshots whose pixels show() queued for the current run


def _set_dwm_cloak(hwnd, on):
    try:
        dwm = ctypes.WinDLL('dwmapi')
        dwm.DwmSetWindowAttribute.argtypes = (W.HWND, W.DWORD, ctypes.c_void_p, W.DWORD)
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        val = ctypes.c_int(1 if on else 0)
        return dwm.DwmSetWindowAttribute(W.HWND(int(hwnd)), 13, ctypes.byref(val), ctypes.sizeof(val)) == 0
    except Exception:
        return False


def _keep_background(hwnd):
    try:
        u = ctypes.WinDLL('user32', use_last_error=True)
        u.GetForegroundWindow.restype = W.HWND
        u.IsIconic.argtypes, u.IsIconic.restype = (W.HWND,), W.BOOL
        u.ShowWindow.argtypes, u.ShowWindow.restype = (W.HWND, ctypes.c_int), W.BOOL
        u.SetWindowPos.argtypes = (W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.UINT)
        u.SetWindowPos.restype = W.BOOL
        fg = u.GetForegroundWindow()
        if u.IsIconic(hwnd):
            cloaked = _set_dwm_cloak(hwnd, True)
            try:
                u.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
                u.SetWindowPos(hwnd, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_BOTTOM synchronously before uncloaking
            finally:
                if cloaked:
                    _set_dwm_cloak(hwnd, False)
        elif fg and fg != hwnd:
            u.SetWindowPos(hwnd, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0400)
    except Exception:
        pass


def _geometry(hwnd):
    _keep_background(hwnd)
    u, dwm = ctypes.WinDLL('user32', use_last_error=True), ctypes.WinDLL('dwmapi')
    u.SetThreadDpiAwarenessContext.argtypes, u.SetThreadDpiAwarenessContext.restype = (W.HANDLE,), W.HANDLE
    for fn in (u.GetWindowRect, u.GetClientRect):
        fn.argtypes, fn.restype = (W.HWND, ctypes.POINTER(W.RECT)), W.BOOL
    u.ClientToScreen.argtypes, u.ClientToScreen.restype = (W.HWND, ctypes.POINTER(W.POINT)), W.BOOL
    u.GetDpiForWindow.argtypes, u.GetDpiForWindow.restype = (W.HWND,), W.UINT
    u.IsIconic.argtypes, u.IsWindowVisible.argtypes = (W.HWND,), (W.HWND,)
    dwm.DwmGetWindowAttribute.argtypes = (W.HWND, W.DWORD, ctypes.c_void_p, W.DWORD)
    previous = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    if not previous:
        raise CaptureError('Cannot establish physical-pixel capture coordinates')
    try:
        if not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
            raise CaptureError('Pinned capture requires a visible, non-minimized window')
        window, frame, client, origin = W.RECT(), W.RECT(), W.RECT(), W.POINT()
        if (not u.GetWindowRect(hwnd, ctypes.byref(window)) or not u.GetClientRect(hwnd, ctypes.byref(client))
                or not u.ClientToScreen(hwnd, ctypes.byref(origin))
                or dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(frame), ctypes.sizeof(frame)) < 0):
            raise CaptureError('Cannot establish pinned window/client/frame bounds')
        dpi = u.GetDpiForWindow(hwnd)
        rects = (tuple(getattr(window, f) for f in ('left', 'top', 'right', 'bottom')),
                 tuple(getattr(frame, f) for f in ('left', 'top', 'right', 'bottom')),
                 (origin.x, origin.y, origin.x + client.right, origin.y + client.bottom))
        if not dpi or any(r[2] <= r[0] or r[3] <= r[1] for r in rects):
            raise CaptureError('Invalid pinned capture size or DPI')
        return Geometry(*rects, dpi)
    finally:
        if not u.SetThreadDpiAwarenessContext(previous):
            raise CaptureError('Capture thread DPI context restoration unconfirmed')


def _session():
    from . import background_mode as mode, background_actions, input_policy, inputs
    session = mode._state['sessions'].get(mode._state['current'])
    if input_policy.is_normal() or session is None:
        raise input_policy.BackgroundBlockedError('No authorized pinned capture target')
    if inputs.check:
        inputs.check()
    if session.state != 'ACTIVE' or getattr(session, '_failed', False):
        raise CaptureError(f'Pinned capture requires ACTIVE; current state {session.state}')
    background_actions._validate(session)
    return session


def _same(snapshot):
    from . import background_mode as mode
    session = _session()
    if (session.identity != snapshot.identity or session._epoch != snapshot.epoch
            or mode._state['pins'].get(session.identity.target_hwnd) != snapshot.marker
            or _geometry(int(session.identity.target_hwnd)) != snapshot.geometry):
        raise CaptureError('Pinned snapshot identity, epoch, geometry or DPI changed; observe again')
    return session


def _fail(error):
    from . import background_mode as mode
    mode._state['problem'] = f'Pinned capture: {error}; no fallback'
    mode._state['needs_observation'].update(mode._state['sessions'])
    _published.clear()
    try:
        mode.input_pause(True)
    except Exception as pause_error:
        mode._state['problem'] += f'; pause unconfirmed: {pause_error}'


def _capture_pinned(session, region=None):
    from . import background_mode as mode
    geometry = _geometry(int(session.identity.target_hwnd))
    identity, epoch = session.identity, session._epoch
    marker = mode._state['pins'][identity.target_hwnd]
    def check():
        current = _session()
        if current.identity != identity or current._epoch != epoch:
            raise CaptureError('Pinned capture epoch changed while waiting')
    img, frame_time = _read_pixels(int(identity.target_hwnd), check)
    if (img.mode != 'RGB' or min(img.size) <= 0 or img.width * img.height > MAX_PIXELS
            or type(frame_time) is not int or frame_time <= 0):
        raise CaptureError('Invalid WGC frame metadata')
    boxes = {r for r in (geometry.window, geometry.frame, geometry.client)
             if (r[2] - r[0], r[3] - r[1]) == img.size}
    if len(boxes) != 1:
        raise CaptureError('WGC frame size does not unambiguously match pinned physical bounds')
    box = boxes.pop()
    snapshot = Snapshot(identity, marker, epoch, geometry, box, img.size, frame_time, uuid.uuid4().hex)
    _same(snapshot)
    if region is not None:
        if not isinstance(region, (tuple, list)) or len(region) != 4 or any(type(v) is not int for v in region):
            raise CaptureError('Pinned capture region must contain four integer screen coordinates')
        x0, y0, x1, y1 = region
        if not (box[0] <= x0 < x1 <= box[2] and box[1] <= y0 < y1 <= box[3]):
            raise CaptureError('Capture region lies outside the pinned frame')
        img = img.crop((x0 - box[0], y0 - box[1], x1 - box[0], y1 - box[1]))
        box = tuple(region)
    return img, box, snapshot


def grab_pinned(region=None):
    from . import background_mode as mode
    with mode._lifecycle:
        session = _session()
        try:
            img, box, _ = _capture_pinned(session, region)
            return img, box
        except TimeoutError:
            raise
        except Exception as error:
            _fail(error)
            if isinstance(error, CaptureError):
                raise
            raise CaptureError(f'Pinned capture failed: {error}') from error


def shot(region=None, max_edge=1280, grid=False, mark_items=None):
    from . import background_mode as mode, vision
    with mode._lifecycle:
        session = _session()  # preserve quarantine errors before any capture work exists
        mode._state['needs_observation'].add(session.identity.target_hwnd)
        _published.pop(session.identity.session, None)
        try:
            if type(max_edge) is not int or not 1 <= max_edge <= 2576:
                raise CaptureError('Pinned capture max_edge must be an integer between 1 and 2576')
            img, box, snapshot = _capture_pinned(session, region)
            result, jpeg = vision._image_shot(img, box, max_edge, grid, mark_items)
            result.background = snapshot
            return result, jpeg
        except TimeoutError:
            raise
        except Exception as error:
            _fail(error)
            if isinstance(error, CaptureError):
                raise
            raise CaptureError(f'Pinned capture failed: {error}') from error


def publish(snapshots):
    """Called only after the response containing the pinned pixels has been built successfully."""
    from . import background_mode as mode
    with mode._lifecycle:
        try:
            for snapshot in snapshots:
                _same(snapshot)
            for snapshot in snapshots:
                _published[snapshot.identity.session] = snapshot
                mode._state['needs_observation'].discard(snapshot.identity.target_hwnd)
        except Exception as error:
            _fail(error)
            raise


def validate(snapshot):
    from . import background_mode as mode
    with mode._lifecycle:
        try:
            if snapshot is None or _published.get(snapshot.identity.session) != snapshot:
                raise CaptureError('Snapshot was not published for this session; observe again')
            return _same(snapshot)
        except Exception as error:
            _fail(error)
            raise


def check_observation(session):
    snapshot = _published.get(session.identity.session)
    if snapshot is not None:
        validate(snapshot)


def invalidate():
    _published.clear()
    _pending.clear()


def _read_exact(stream, n):
    chunks, got = [], 0
    while got < n:
        chunk = stream.read(n - got)
        if not chunk:
            return None
        chunks.append(chunk)
        got += len(chunk)
    return chunks[0] if len(chunks) == 1 else b''.join(chunks)


class _CaptureDaemon:
    """Persistent HWND-scoped capture worker keeping WinRT/D3D11/WGC warm while preserving child isolation."""

    def __init__(self, popen=None):
        self._popen = popen
        self._lock = threading.Lock()
        self._child = None
        self._queue = queue.Queue()

    def _start(self):
        if self._child is not None and self._child.poll() is None:
            return
        self.stop()
        q = queue.Queue()
        self._queue = q
        env = dict(os.environ)
        env['PYTHONPATH'] = os.pathsep.join(p for p in sys.path if p and Path(p).is_dir())
        popen = self._popen or subprocess.Popen
        child = popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), '--daemon'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.PIPE, env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        self._child = child
        threading.Thread(target=self._reader, args=(child, q), daemon=True).start()

    @staticmethod
    def _reader(child, out_q):
        try:
            while True:
                hlen_raw = _read_exact(child.stdout, 4)
                if hlen_raw is None:
                    out_q.put(('eof', None, None))
                    return
                (hlen,) = struct.unpack('>I', hlen_raw)
                if hlen == 0 or hlen > 8192:
                    out_q.put(('err', 'Invalid WGC daemon header length', None))
                    return
                hdr_raw = _read_exact(child.stdout, hlen)
                if hdr_raw is None:
                    out_q.put(('eof', None, None))
                    return
                hdr = json.loads(hdr_raw.decode('utf8'))
                if hdr.get('error'):
                    out_q.put(('ok', hdr, b''))
                    continue
                w, h = hdr.get('width'), hdr.get('height')
                if type(w) is not int or type(h) is not int or min(w, h) <= 0 or w * h > MAX_PIXELS:
                    out_q.put(('err', 'Invalid WGC daemon pixel dimensions', None))
                    return
                px = _read_exact(child.stdout, w * h * 4)
                if px is None:
                    out_q.put(('eof', None, None))
                    return
                out_q.put(('ok', hdr, px))
        except Exception as exc:
            out_q.put(('err', str(exc), None))

    def stop(self):
        child, self._child = self._child, None
        if child is None:
            return
        if child.poll() is None:
            try:
                child.kill()
            except OSError:
                pass
        try:
            child.wait(timeout=.5)
        except Exception:
            pass
        for stream in (getattr(child, 'stdin', None), getattr(child, 'stdout', None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def prewarm(self):
        with self._lock:
            self._start()

    def capture(self, ticket, check, timeout=None):
        limit = TIMEOUT if timeout is None else timeout
        with self._lock:
            self._start()
            child, out_q = self._child, self._queue
            line = json.dumps(ticket, separators=(',', ':')).encode('ascii') + b'\n'
            deadline = time.monotonic() + limit
            try:
                child.stdin.write(line)
                child.stdin.flush()
                while True:
                    check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise CaptureError('WGC snapshot timeout; own capture child stopped')
                    try:
                        kind, hdr, px = out_q.get(timeout=min(.01, remaining))
                        break
                    except queue.Empty:
                        if child.poll() is not None:
                            raise CaptureError(f'WGC child exited ({child.returncode})')
            except BaseException:
                self.stop()
                raise
            if kind != 'ok':
                self.stop()
                raise CaptureError(hdr or 'WGC daemon EOF')
            if hdr.get('error'):
                raise CaptureError(f'WGC child failed: {hdr["error"]}')
            width, height, ticks = hdr.get('width'), hdr.get('height'), hdr.get('frameTime')
            if (type(width) is not int or type(height) is not int or min(width, height) <= 0
                    or width * height > MAX_PIXELS or len(px) != width * height * 4):
                self.stop()
                raise CaptureError('Invalid WGC child pixel dimensions')
            return Image.frombytes('RGB', (width, height), px, 'raw', 'BGRX'), ticks


_DAEMON = _CaptureDaemon()
atexit.register(_DAEMON.stop)


def prewarm():
    try:
        _DAEMON.prewarm()
    except Exception:
        pass


def _read_pixels(hwnd, check):
    from . import background_mode as mode
    session = _session()
    ticket = {'hwnd': str(hwnd), 'pid': session.identity.target_pid, 'start': session.identity.start_ticks,
              'marker': mode._state['pins'][str(hwnd)]}
    if subprocess.Popen is _REAL_POPEN:
        return _DAEMON.capture(ticket, check)
    payload = json.dumps(ticket).encode('ascii')
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(p for p in sys.path if p and Path(p).is_dir())
    child = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '--capture', str(hwnd)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.PIPE, env=env,
        creationflags=subprocess.CREATE_NO_WINDOW)
    deadline = time.monotonic() + TIMEOUT
    try:
        while True:
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureError('WGC snapshot timeout; own capture child stopped')
            try:
                data, _ = child.communicate(input=payload, timeout=min(.02, remaining))
                break
            except subprocess.TimeoutExpired:
                payload = None  # communicate already wrote/closed stdin; never resend a ticket
        header, separator, pixels = data.partition(b'\n')
        if not separator or len(header) > 4096:
            raise CaptureError('Invalid WGC child response')
        value = json.loads(header)
        if child.returncode != 0 or value.get('error'):
            raise CaptureError(f'WGC child failed: {value.get("error", child.returncode)}')
        width, height, ticks = value.get('width'), value.get('height'), value.get('frameTime')
        if (type(width) is not int or type(height) is not int or min(width, height) <= 0
                or width * height > MAX_PIXELS or len(pixels) != width * height * 4):
            raise CaptureError('Invalid WGC child pixel dimensions')
        return Image.frombytes('RGB', (width, height), pixels, 'raw', 'BGRX'), ticks
    finally:
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=.5)
        finally:
            for stream in (getattr(child, 'stdin', None), child.stdout):
                if stream is not None:
                    stream.close()


def _ticket_property(hwnd, name):
    u = ctypes.WinDLL('user32', use_last_error=True)
    u.GetPropW.argtypes, u.GetPropW.restype = (W.HWND, W.LPCWSTR), W.HANDLE
    return u.GetPropW(hwnd, name)


def _identify_child(hwnd):
    """Lightweight PID + start-ticks lookup for the disposable capture child without importing background_mode."""
    u = ctypes.WinDLL('user32', use_last_error=True)
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    u.GetWindowThreadProcessId.argtypes = (W.HWND, ctypes.POINTER(W.DWORD))
    k.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
    k.OpenProcess.restype = W.HANDLE
    k.GetProcessTimes.argtypes = (W.HANDLE,) + (ctypes.POINTER(W.FILETIME),) * 4
    k.CloseHandle.argtypes = (W.HANDLE,)
    pid = W.DWORD()
    if type(hwnd) is not int or hwnd <= 0 or not u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        raise ValueError(f'No window {hwnd!r}')
    handle = k.OpenProcess(0x1000, False, pid.value)
    if not handle:
        raise OSError(ctypes.get_last_error(), f'Cannot query process {pid.value}')
    try:
        times = [W.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(handle, *map(ctypes.byref, times)):
            raise OSError(ctypes.get_last_error(), f'Cannot read start time of process {pid.value}')
    finally:
        k.CloseHandle(handle)
    return pid.value, str((times[0].dwHighDateTime << 32 | times[0].dwLowDateTime) + 504911232000000000)


def _validate_ticket(ticket):
    if __name__ == '__main__':
        ident = _identify_child
    else:
        from winhands.background_mode import identify as ident
    if (not isinstance(ticket, dict) or set(ticket) != {'hwnd', 'pid', 'start', 'marker'}
            or not isinstance(ticket['hwnd'], str) or re.fullmatch(r'[1-9][0-9]{0,18}', ticket['hwnd']) is None
            or type(ticket['pid']) is not int or not 0 < ticket['pid'] <= 0xffffffff
            or not isinstance(ticket['start'], str) or not ticket['start'].isascii() or not ticket['start'].isdecimal()
            or not isinstance(ticket['marker'], str)
            or re.fullmatch(r'WinHands\.Background\.[0-9a-f]{32}', ticket['marker']) is None):
        raise CaptureError('Invalid capture identity ticket')
    hwnd = int(ticket['hwnd'])
    if ident(hwnd) != (ticket['pid'], ticket['start']) or _ticket_property(hwnd, ticket['marker']) != 1:
        raise CaptureError('Capture child target identity or window generation changed')
    return hwnd


def _com_call(pointer, slot, restype, argtypes, *args):
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(table[slot])(pointer, *args)


def _device():
    from winrt.windows.graphics.directx.direct3d11.interop import create_direct3d11_device_from_dxgi_device
    create = ctypes.WinDLL('d3d11').D3D11CreateDevice
    create.argtypes = (ctypes.c_void_p, W.UINT, W.HMODULE, W.UINT, ctypes.c_void_p, W.UINT, W.UINT,
                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_void_p)
    create.restype = ctypes.c_long
    device, dxgi = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        result = create(None, 1, None, 0x20, None, 0, 7, ctypes.byref(device), None, None)
        if result < 0:
            raise CaptureError(f'D3D11CreateDevice failed: {result & 0xffffffff:08x}')
        iid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID('54ec77fa-1377-44e6-8c32-88fd5f44c84c').bytes_le)
        result = _com_call(device, 0, ctypes.c_long, (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                           ctypes.byref(iid), ctypes.byref(dxgi))
        if result < 0:
            raise CaptureError(f'IDXGIDevice query failed: {result & 0xffffffff:08x}')
        return create_direct3d11_device_from_dxgi_device(dxgi.value)
    finally:
        for pointer in (dxgi, device):
            if pointer:
                _com_call(pointer, 2, W.ULONG, ())


def _is_window_visible_open(hwnd):
    u = ctypes.WinDLL('user32', use_last_error=True)
    u.IsWindow.argtypes, u.IsWindow.restype = (W.HWND,), W.BOOL
    u.IsWindowVisible.argtypes, u.IsWindowVisible.restype = (W.HWND,), W.BOOL
    u.IsIconic.argtypes, u.IsIconic.restype = (W.HWND,), W.BOOL
    return bool(u.IsWindow(hwnd) and u.IsWindowVisible(hwnd) and not u.IsIconic(hwnd))


def _wgc_read(hwnd, ticket):
    from winrt.windows.graphics.capture import Direct3D11CaptureFramePool, GraphicsCaptureSession
    from winrt.windows.graphics.capture.interop import create_for_window
    from winrt.windows.graphics.directx import DirectXPixelFormat
    from winrt.windows.graphics.imaging import SoftwareBitmap
    from winrt.windows.storage.streams import Buffer
    from winrt.windows.foundation import AsyncStatus
    if not GraphicsCaptureSession.is_supported():
        raise CaptureError('WGC is not supported on this device')
    _validate_ticket(ticket)
    device = _device()
    _validate_ticket(ticket)
    item = create_for_window(hwnd)
    _validate_ticket(ticket)
    size = item.size
    if min(size.width, size.height) <= 0 or size.width * size.height > MAX_PIXELS:
        raise CaptureError('WGC item dimensions exceed the bounded snapshot')
    pool = Direct3D11CaptureFramePool.create_free_threaded(
        device, DirectXPixelFormat.B8_G8_R8_A8_UINT_NORMALIZED, 1, size)
    session = frame = bitmap = None
    closed = []
    token = item.add_closed(lambda *args: closed.append(True))
    try:
        session = pool.create_capture_session(item)
        session.is_cursor_capture_enabled = False
        session.start_capture()
        first_deadline = time.monotonic() + WGC_FIRST_FRAME_TIMEOUT
        while frame is None:
            if closed or time.monotonic() >= first_deadline:
                raise CaptureError('WGC target closed or frame timed out')
            frame = pool.try_get_next_frame()
            if frame is None:
                time.sleep(.005)
        content = frame.content_size
        if min(content.width, content.height) <= 0 or content.width > size.width or content.height > size.height:
            raise CaptureError('WGC frame resized outside its allocation')
        read_deadline = time.monotonic() + TIMEOUT
        operation = SoftwareBitmap.create_copy_from_surface_async(frame.surface)
        while operation.status == AsyncStatus.STARTED:
            if closed or time.monotonic() >= read_deadline:
                operation.cancel()
                raise CaptureError('WGC surface readback timed out or target closed')
            time.sleep(.005)
        bitmap = operation.get_results()
        if (bitmap.pixel_width, bitmap.pixel_height) != (size.width, size.height):
            raise CaptureError('WGC readback size changed')
        buffer = Buffer(size.width * size.height * 4)
        bitmap.copy_to_buffer(buffer)
        _validate_ticket(ticket)
        if closed:
            raise CaptureError('WGC target closed during pixel readback')
        image = Image.frombytes('RGBA', (size.width, size.height), bytes(memoryview(buffer)))
        image = image.crop((0, 0, content.width, content.height))
        ticks = round(frame.system_relative_time.total_seconds() * 10_000_000)
        return {'width': image.width, 'height': image.height, 'frameTime': ticks}, image.tobytes()
    finally:
        item.remove_closed(token)
        for resource in (bitmap, frame, session, pool):
            if resource is not None:
                resource.close()


def _print_window_read(hwnd, ticket):
    """HWND-scoped PrintWindow(PW_RENDERFULLCONTENT) fallback when WGC stalls on occluded windows."""
    u = ctypes.WinDLL('user32', use_last_error=True)
    g = ctypes.WinDLL('gdi32', use_last_error=True)
    dwm = ctypes.WinDLL('dwmapi')
    u.SetThreadDpiAwarenessContext.argtypes, u.SetThreadDpiAwarenessContext.restype = (W.HANDLE,), W.HANDLE
    u.IsIconic.argtypes, u.IsIconic.restype = (W.HWND,), W.BOOL
    u.IsWindowVisible.argtypes, u.IsWindowVisible.restype = (W.HWND,), W.BOOL
    u.GetWindowRect.argtypes, u.GetWindowRect.restype = (W.HWND, ctypes.POINTER(W.RECT)), W.BOOL
    u.GetWindowDC.argtypes, u.GetWindowDC.restype = (W.HWND,), W.HDC
    u.ReleaseDC.argtypes, u.ReleaseDC.restype = (W.HWND, W.HDC), ctypes.c_int
    u.PrintWindow.argtypes, u.PrintWindow.restype = (W.HWND, W.HDC, W.UINT), W.BOOL
    g.CreateCompatibleDC.argtypes, g.CreateCompatibleDC.restype = (W.HDC,), W.HDC
    g.CreateCompatibleBitmap.argtypes, g.CreateCompatibleBitmap.restype = (W.HDC, ctypes.c_int, ctypes.c_int), W.HBITMAP
    g.SelectObject.argtypes, g.SelectObject.restype = (W.HDC, W.HGDIOBJ), W.HGDIOBJ
    g.DeleteObject.argtypes, g.DeleteObject.restype = (W.HGDIOBJ,), W.BOOL
    g.DeleteDC.argtypes, g.DeleteDC.restype = (W.HDC,), W.BOOL
    g.GetDIBits.argtypes = (W.HDC, W.HBITMAP, W.UINT, W.UINT, ctypes.c_void_p, ctypes.c_void_p, W.UINT)
    g.GetDIBits.restype = ctypes.c_int
    dwm.DwmGetWindowAttribute.argtypes = (W.HWND, W.DWORD, ctypes.c_void_p, W.DWORD)

    previous = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    if not previous:
        raise CaptureError('Cannot establish physical-pixel PrintWindow coordinates')
    try:
        _validate_ticket(ticket)
        if not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
            raise CaptureError('Pinned PrintWindow requires a visible, non-minimized window')
        window, frame = W.RECT(), W.RECT()
        if (not u.GetWindowRect(hwnd, ctypes.byref(window))
                or dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(frame), ctypes.sizeof(frame)) < 0):
            raise CaptureError('Cannot establish pinned window/frame bounds for PrintWindow')
        win_rect = (window.left, window.top, window.right, window.bottom)
        frame_rect = (frame.left, frame.top, frame.right, frame.bottom)
        w, h = win_rect[2] - win_rect[0], win_rect[3] - win_rect[1]
        if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
            raise CaptureError('Invalid PrintWindow bounds')

        wdc = mdc = bmp = old = None
        try:
            wdc = u.GetWindowDC(hwnd)
            if not wdc:
                raise CaptureError('GetWindowDC failed')
            mdc = g.CreateCompatibleDC(wdc)
            if not mdc:
                raise CaptureError('CreateCompatibleDC failed')
            bmp = g.CreateCompatibleBitmap(wdc, w, h)
            if not bmp:
                raise CaptureError('CreateCompatibleBitmap failed')
            old = g.SelectObject(mdc, bmp)
            if not u.PrintWindow(hwnd, mdc, 2):  # PW_RENDERFULLCONTENT
                raise CaptureError('PrintWindow failed')
            bi = (ctypes.c_uint32 * 10)(40, w, (-h) & 0xFFFFFFFF, 1 | (32 << 16), 0, 0, 0, 0, 0, 0)
            buf = ctypes.create_string_buffer(w * h * 4)
            if not g.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0):
                raise CaptureError('GetDIBits failed')
            img = Image.frombuffer('RGB', (w, h), buf, 'raw', 'BGRX', 0, 1).copy()
        finally:
            if mdc and old:
                g.SelectObject(mdc, old)
            if bmp:
                g.DeleteObject(bmp)
            if mdc:
                g.DeleteDC(mdc)
            if wdc:
                u.ReleaseDC(hwnd, wdc)

        _validate_ticket(ticket)
        if max(e[1] for e in img.getextrema()) == 0:
            raise CaptureError('PrintWindow returned empty black frame')
        if (win_rect[0] <= frame_rect[0] < frame_rect[2] <= win_rect[2]
                and win_rect[1] <= frame_rect[1] < frame_rect[3] <= win_rect[3]):
            img = img.crop((frame_rect[0] - win_rect[0], frame_rect[1] - win_rect[1],
                            frame_rect[2] - win_rect[0], frame_rect[3] - win_rect[1]))
        if min(img.size) <= 0 or img.width * img.height > MAX_PIXELS:
            raise CaptureError('Invalid PrintWindow cropped dimensions')
        ticks = max(1, int(time.monotonic_ns() // 100))
        return {'width': img.width, 'height': img.height, 'frameTime': ticks}, img.tobytes('raw', 'BGRX')
    finally:
        if not u.SetThreadDpiAwarenessContext(previous):
            raise CaptureError('Capture thread DPI context restoration unconfirmed')


class _DaemonCapturer:
    def __init__(self):
        self._d3d = None
        self._stream = None

    def _close_stream(self):
        s, self._stream = self._stream, None
        if s is None:
            return
        try:
            s['item'].remove_closed(s['token'])
        except Exception:
            pass
        for res in (s.get('session'), s.get('pool')):
            if res is not None:
                try:
                    res.close()
                except Exception:
                    pass

    def _ensure_stream(self, hwnd, marker):
        from winrt.windows.graphics.capture import Direct3D11CaptureFramePool, GraphicsCaptureSession
        from winrt.windows.graphics.capture.interop import create_for_window
        from winrt.windows.graphics.directx import DirectXPixelFormat
        if not GraphicsCaptureSession.is_supported():
            raise CaptureError('WGC is not supported on this device')
        if self._d3d is None:
            self._d3d = _device()
        s = self._stream
        if s is not None and (s['hwnd'] != hwnd or s['marker'] != marker or s['closed']):
            self._close_stream()
            s = None
        if s is None:
            item = create_for_window(hwnd)
            size = item.size
            if min(size.width, size.height) <= 0 or size.width * size.height > MAX_PIXELS:
                raise CaptureError('WGC item dimensions exceed the bounded snapshot')
            closed = []
            token = item.add_closed(lambda *args: closed.append(True))
            pool = session = None
            try:
                pool = Direct3D11CaptureFramePool.create_free_threaded(
                    self._d3d, DirectXPixelFormat.B8_G8_R8_A8_UINT_NORMALIZED, 2, size)
                session = pool.create_capture_session(item)
                session.is_cursor_capture_enabled = False
                session.start_capture()
            except Exception:
                try:
                    item.remove_closed(token)
                except Exception:
                    pass
                for res in (session, pool):
                    if res is not None:
                        try:
                            res.close()
                        except Exception:
                            pass
                self._d3d = None
                raise
            s = {'hwnd': hwnd, 'marker': marker, 'size': (size.width, size.height),
                 'item': item, 'pool': pool, 'session': session, 'closed': closed, 'token': token, 'fresh': True}
            self._stream = s
        return s

    def _wgc_fast(self, hwnd, ticket):
        from winrt.windows.graphics.imaging import SoftwareBitmap
        from winrt.windows.storage.streams import Buffer
        from winrt.windows.foundation import AsyncStatus
        _validate_ticket(ticket)
        s = self._ensure_stream(hwnd, ticket['marker'])
        _validate_ticket(ticket)
        pool, closed = s['pool'], s['closed']
        sw, sh = s['size']
        was_fresh = s.get('fresh', False)
        s['fresh'] = False
        frame = bitmap = None
        try:
            while True:
                nxt = pool.try_get_next_frame()
                if nxt is None:
                    break
                if frame is not None:
                    frame.close()
                frame = nxt
            deadline = time.monotonic() + (WGC_DAEMON_WAIT if was_fresh else 0.0)
            while frame is None:
                if closed:
                    self._close_stream()
                    raise CaptureError('WGC target closed')
                if time.monotonic() >= deadline:
                    raise CaptureError('WGC idle frame timeout')
                frame = pool.try_get_next_frame()
                if frame is None:
                    time.sleep(.004)
            content = frame.content_size
            if min(content.width, content.height) <= 0 or content.width > sw or content.height > sh:
                self._close_stream()
                raise CaptureError('WGC frame resized outside its allocation')
            if (content.width, content.height) != (sw, sh):
                # Re-recreate pool on next capture if window shrunk significantly
                pass
            read_deadline = time.monotonic() + TIMEOUT
            op = SoftwareBitmap.create_copy_from_surface_async(frame.surface)
            while op.status == AsyncStatus.STARTED:
                if closed or time.monotonic() >= read_deadline:
                    op.cancel()
                    self._close_stream()
                    raise CaptureError('WGC surface readback timed out or target closed')
                time.sleep(.003)
            bitmap = op.get_results()
            if (bitmap.pixel_width, bitmap.pixel_height) != (sw, sh):
                self._close_stream()
                raise CaptureError('WGC readback size changed')
            buffer = Buffer(sw * sh * 4)
            bitmap.copy_to_buffer(buffer)
            _validate_ticket(ticket)
            if closed:
                self._close_stream()
                raise CaptureError('WGC target closed during pixel readback')
            raw = bytes(memoryview(buffer))
            if (content.width, content.height) != (sw, sh):
                img = Image.frombytes('RGBA', (sw, sh), raw).crop((0, 0, content.width, content.height))
                raw = img.tobytes()
                w, h = img.width, img.height
            else:
                w, h = sw, sh
            ticks = max(1, round(frame.system_relative_time.total_seconds() * 10_000_000))
            return {'width': w, 'height': h, 'frameTime': ticks}, raw
        finally:
            for res in (bitmap, frame):
                if res is not None:
                    res.close()

    def capture(self, ticket):
        hwnd = _validate_ticket(ticket)
        _keep_background(hwnd)
        try:
            return self._wgc_fast(hwnd, ticket)
        except Exception as wgc_error:
            _validate_ticket(ticket)
            if not _is_window_visible_open(hwnd):
                self._close_stream()
                raise wgc_error if isinstance(wgc_error, CaptureError) else CaptureError(str(wgc_error))
            return _print_window_read(hwnd, ticket)


def _run_daemon():
    capturer = _DaemonCapturer()
    try:
        capturer._d3d = _device()
    except Exception:
        capturer._d3d = None
    stdin_b, stdout_b = sys.stdin.buffer, sys.stdout.buffer
    try:
        while True:
            line = stdin_b.readline(4097)
            if not line:
                break
            try:
                if len(line) > 4096:
                    raise CaptureError('Capture identity ticket exceeds 4KiB')
                ticket = json.loads(line)
                hdr, raw = capturer.capture(ticket)
                hdr_bytes = json.dumps(hdr, separators=(',', ':')).encode('ascii')
                stdout_b.write(struct.pack('>I', len(hdr_bytes)) + hdr_bytes + raw)
                stdout_b.flush()
            except Exception as exc:
                err_bytes = json.dumps({'error': f'{type(exc).__name__}: {exc}'}).encode('utf8')
                stdout_b.write(struct.pack('>I', len(err_bytes)) + err_bytes)
                stdout_b.flush()
    finally:
        capturer._close_stream()


def _worker(ticket):
    hwnd = _validate_ticket(ticket)
    _keep_background(hwnd)
    try:
        return _wgc_read(hwnd, ticket)
    except Exception as wgc_error:
        _validate_ticket(ticket)
        if not _is_window_visible_open(hwnd):
            raise wgc_error if isinstance(wgc_error, CaptureError) else CaptureError(str(wgc_error))
        return _print_window_read(hwnd, ticket)


if __name__ == '__main__':
    if len(sys.argv) == 2 and sys.argv[1] == '--daemon':
        _run_daemon()
        raise SystemExit(0)
    try:
        if len(sys.argv) != 3 or sys.argv[1] != '--capture' or not sys.argv[2].isdecimal():
            raise CaptureError('Explicit HWND capture worker arguments required')
        payload = sys.stdin.buffer.read(4097)
        if len(payload) > 4096:
            raise CaptureError('Capture identity ticket exceeds 4KiB')
        ticket = json.loads(payload)
        if ticket.get('hwnd') != sys.argv[2]:
            raise CaptureError('Capture HWND differs from its identity ticket')
        header, data = _worker(ticket)
        sys.stdout.buffer.write(json.dumps(header).encode('ascii') + b'\n' + data)
        sys.stdout.buffer.flush()
    except Exception as error:
        sys.stdout.buffer.write(json.dumps({'error': f'{type(error).__name__}: {error}'}).encode('utf8') + b'\n')
        sys.stdout.buffer.flush()
        raise SystemExit(1)

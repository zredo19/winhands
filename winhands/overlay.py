"""Window-scoped AI overlay: modern gradient rounded border, compact floating status pill, and virtual cursor.

All layers are unowned per-pixel-alpha layered windows (UpdateLayeredWindow): click-through
(WS_EX_TRANSPARENT), never activated (WS_EX_NOACTIVATE), excluded from taskbar (WS_EX_TOOLWINDOW),
excluded from capture (WDA_EXCLUDEFROMCAPTURE), and stacked directly above the target window in
Z-order (non-TOPMOST unless the target itself is topmost). Any window the user keeps in front of
the target naturally covers the overlay; minimized, ghosted, off-screen, or 100%-occluded targets
hide all overlay layers immediately with zero idle timer cost.

Performance architecture:
- 4 thin perimeter edge strips (top/bottom/left/right, ~22px deep) instead of full-screen bitmaps:
  ~0.5 MB total at 1080p (~30x lighter than full-screen layers) and <3 ms render on resize.
- Persistent per-layer GDI DIBSection reused across paints (zero per-frame CreateDIBSection churn).
- Separate tiny cached dot sprite layer for acting/thinking pulse (zero 30fps full-banner compositing).
- Breathing animation uses constant-alpha UpdateLayeredWindow (zero pixel uploads).
- Lazy numpy/PIL imports: zero startup overhead until a visible overlay frame is actually rendered.
"""
import ctypes, functools, math, os, threading, time
from ctypes import wintypes as W

LINE = 2.6                                      # luminous gradient border stroke in logical px
GLOW = 26                                       # refined inner ambient glow reach in logical px
CLIP = GLOW                                     # backwards-compatible alias
CORNER_R = 8                                    # Windows 11 restored window corner radius in logical px
PILL_H = 30                                     # sleek floating status pill height in logical px
PILL_MARGIN = 14                                # shadow padding around pill in logical px
SS = 2                                          # 2x supersampling: crisp AA, 4x faster than 4x

PALETTES = {  # (A bright highlight, B rich deep): diagonal 135deg gradient per AI provider
    "claude": ((255, 152, 74), (217, 94, 62)),        # warm radiant orange -> coral
    "antigravity": ((56, 189, 248), (59, 108, 246)),  # electric sky cyan -> cobalt blue
    "codex": ((226, 229, 236), (120, 126, 140)),      # crisp platinum -> slate gray
}
STATES = {"acting": 1.0, "thinking": 0.66, "paused": 0.38, "stopped": 0.0}
STATUS = {
    "acting": "is working",
    "thinking": "is thinking…",
    "paused": "is paused",
    "stopped": "stopped",
}
KEYS = ("Ctrl", "Alt", "Q")
ANIM_DOT = ("acting", "thinking")
HOT = (32, 26)
ARROW = [
    ("M", 32, 26), ("L", 47, 33.2), ("C", 47.7, 33.5, 47.6, 34.5, 46.9, 34.7),
    ("L", 40.9, 36.3), ("L", 39.2, 42.3), ("C", 39, 43, 38, 43.1, 37.7, 42.4),
]
WM_APP, WM_TIMER = 0x8000, 0x0113
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
WDA_EXCLUDEFROMCAPTURE = 0x11
GW_HWNDPREV = 3
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

_SHELL_CLASSES = frozenset({
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "ApplicationFrameWindow",
})
_EDGE_NAMES = ("top", "bottom", "left", "right")
_LAYER_ORDER = ("top", "bottom", "left", "right", "banner", "dot", "halo", "arrow")


def provider_for(client_name):
    """Palette key for an MCP client name (WINHANDS_PROVIDER overrides); unknown -> claude."""
    n = (os.environ.get("WINHANDS_PROVIDER") or client_name or "").lower()
    if n in PALETTES:
        return n
    if any(k in n for k in ("antigravity", "agy", "gemini")):
        return "antigravity"
    if any(k in n for k in ("codex", "openai", "chatgpt")):
        return "codex"
    return "claude"


def border_enabled():
    """Border + floating status pill are ON by default; WINHANDS_BORDER=0 or WINHANDS_TAKEOVER_BORDER=0 disables."""
    val = os.environ.get("WINHANDS_BORDER")
    if val is None:
        val = os.environ.get("WINHANDS_TAKEOVER_BORDER", "1")
    return val != "0"


_u = ctypes.WinDLL("user32", use_last_error=True)
_g = ctypes.WinDLL("gdi32", use_last_error=True)
_shc = ctypes.WinDLL("shcore")
try:
    _dwm = ctypes.WinDLL("dwmapi")
except OSError:
    _dwm = None


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", W.DWORD), ("rcMonitor", W.RECT), ("rcWork", W.RECT), ("dwFlags", W.DWORD)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG), ("biPlanes", W.WORD),
        ("biBitCount", W.WORD), ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
        ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG), ("biClrUsed", W.DWORD),
        ("biClrImportant", W.DWORD),
    ]


_P = ctypes.POINTER
_ENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
for _f, _res, _args in [
    (_u.CreateWindowExW, W.HWND, (W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID)),
    (_u.DestroyWindow, W.BOOL, (W.HWND,)),
    (_u.SetWindowDisplayAffinity, W.BOOL, (W.HWND, W.DWORD)),
    (_u.PostMessageW, W.BOOL, (W.HWND, W.UINT, W.WPARAM, W.LPARAM)),
    (_u.GetMessageW, W.BOOL, (_P(W.MSG), W.HWND, W.UINT, W.UINT)),
    (_u.DispatchMessageW, W.LPARAM, (_P(W.MSG),)),
    (_u.ShowWindow, W.BOOL, (W.HWND, ctypes.c_int)),
    (_u.SetTimer, ctypes.c_size_t, (W.HWND, ctypes.c_size_t, W.UINT, W.LPVOID)),
    (_u.KillTimer, W.BOOL, (W.HWND, ctypes.c_size_t)),
    (_u.SetWindowPos, W.BOOL, (W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.UINT)),
    (_u.IsWindow, W.BOOL, (W.HWND,)),
    (_u.IsWindowVisible, W.BOOL, (W.HWND,)),
    (_u.IsIconic, W.BOOL, (W.HWND,)),
    (_u.IsZoomed, W.BOOL, (W.HWND,)),
    (_u.GetWindowRect, W.BOOL, (W.HWND, _P(W.RECT))),
    (_u.GetWindowLongW, W.LONG, (W.HWND, ctypes.c_int)),
    (_u.GetWindow, W.HWND, (W.HWND, W.UINT)),
    (_u.GetClassNameW, ctypes.c_int, (W.HWND, W.LPWSTR, ctypes.c_int)),
    (_u.EnumWindows, W.BOOL, (_ENUMPROC, W.LPARAM)),
    (_u.GetSystemMetrics, ctypes.c_int, (ctypes.c_int,)),
    (_u.GetCursorPos, W.BOOL, (_P(W.POINT),)),
    (_u.GetForegroundWindow, W.HWND, ()),
    (_u.GetLayeredWindowAttributes, W.BOOL, (W.HWND, _P(W.COLORREF), _P(ctypes.c_ubyte), _P(W.DWORD))),
    (_u.MonitorFromWindow, W.HMONITOR, (W.HWND, W.DWORD)),
    (_u.MonitorFromPoint, W.HMONITOR, (W.POINT, W.DWORD)),
    (_u.GetMonitorInfoW, W.BOOL, (W.HMONITOR, _P(MONITORINFO))),
    (_shc.GetDpiForMonitor, W.LONG, (W.HMONITOR, ctypes.c_int, _P(W.UINT), _P(W.UINT))),
    (_u.GetDC, W.HDC, (W.HWND,)),
    (_u.ReleaseDC, ctypes.c_int, (W.HWND, W.HDC)),
    (_g.CreateCompatibleDC, W.HDC, (W.HDC,)),
    (_g.CreateDIBSection, W.HBITMAP, (W.HDC, W.LPVOID, W.UINT, _P(W.LPVOID), W.HANDLE, W.DWORD)),
    (_g.SelectObject, W.HGDIOBJ, (W.HDC, W.HGDIOBJ)),
    (_g.DeleteObject, W.BOOL, (W.HGDIOBJ,)),
    (_g.DeleteDC, W.BOOL, (W.HDC,)),
    (_u.UpdateLayeredWindow, W.BOOL, (W.HWND, W.HDC, _P(W.POINT), _P(W.SIZE), W.HDC, _P(W.POINT),
                                      W.DWORD, W.LPVOID, W.DWORD)),
]:
    _f.restype, _f.argtypes = _res, _args
if _dwm is not None:
    _dwm.DwmGetWindowAttribute.argtypes = (W.HWND, W.DWORD, W.LPVOID, W.DWORD)
    _dwm.DwmGetWindowAttribute.restype = W.LONG


def monitor(where=0):
    """((left, top, right, bottom), scale) of the monitor of `where`: a window handle, or an (x, y) screen point;
    the primary one when it is 0 or a closed window."""
    if isinstance(where, tuple):
        hm = _u.MonitorFromPoint(W.POINT(int(where[0]), int(where[1])), 2)  # MONITOR_DEFAULTTONEAREST
    elif where and _u.IsWindow(where):
        hm = _u.MonitorFromWindow(where, 1)
    else:
        hm = _u.MonitorFromPoint(W.POINT(0, 0), 1)                           # MONITOR_DEFAULTTOPRIMARY
    mi = MONITORINFO(ctypes.sizeof(MONITORINFO))
    _u.GetMonitorInfoW(hm, ctypes.byref(mi))
    dpi = W.UINT(96)
    _shc.GetDpiForMonitor(hm, 0, ctypes.byref(dpi), ctypes.byref(W.UINT()))
    r = mi.rcMonitor
    return (r.left, r.top, r.right, r.bottom), dpi.value / 96


def _virtual_bounds():
    x0 = _u.GetSystemMetrics(76)
    y0 = _u.GetSystemMetrics(77)
    w = _u.GetSystemMetrics(78) or _u.GetSystemMetrics(0)
    h = _u.GetSystemMetrics(79) or _u.GetSystemMetrics(1)
    return x0, y0, x0 + w, y0 + h


def _window_bounds(hwnd):
    """Visible frame bounds (left, top, right, bottom) via DWMWA_EXTENDED_FRAME_BOUNDS, fallback GetWindowRect."""
    if not hwnd or not _u.IsWindow(hwnd):
        return None
    r = W.RECT()
    if _dwm is not None and _dwm.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)) == 0:
        if r.right > r.left and r.bottom > r.top:
            return r.left, r.top, r.right, r.bottom
    if _u.GetWindowRect(hwnd, ctypes.byref(r)) and r.right > r.left and r.bottom > r.top:
        return r.left, r.top, r.right, r.bottom
    return None


def _is_topmost(hwnd):
    return bool(hwnd and (_u.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST))


def _is_cloaked(hwnd):
    if _dwm is None or not hwnd:
        return False
    v = W.DWORD(0)
    return _dwm.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), 4) == 0 and bool(v.value)


def _class_name(hwnd):
    buf = ctypes.create_unicode_buffer(64)
    _u.GetClassNameW(hwnd, buf, 64)
    return buf.value


def _is_occluded(hwnd, bounds, skip=()):
    """True when opaque top-level windows strictly above `hwnd` completely cover `bounds` (fast pure Win32)."""
    if not hwnd or not bounds:
        return True
    x0, y0, x1, y1 = bounds
    if x1 <= x0 or y1 <= y0:
        return True
    # Sample interior 3x3 grid (inset 12px from edges to ignore Win11 drop shadows / 1px edge peeks)
    ix0, iy0 = x0 + min(12, (x1 - x0) // 4), y0 + min(12, (y1 - y0) // 4)
    ix1, iy1 = x1 - min(12, (x1 - x0) // 4), y1 - min(12, (y1 - y0) // 4)
    mx, my = (ix0 + ix1) // 2, (iy0 + iy1) // 2
    pts = [(ix0, iy0), (mx, iy0), (ix1, iy0),
           (ix0, my), (mx, my), (ix1, my),
           (ix0, iy1), (mx, iy1), (ix1, iy1)]
    uncovered = set(range(len(pts)))
    skip_s = set(skip)
    r = W.RECT()

    def _cb(h, _):
        if h == hwnd:
            return False
        if h in skip_s or not _u.IsWindowVisible(h) or _u.IsIconic(h):
            return True
        ex = _u.GetWindowLongW(h, GWL_EXSTYLE)
        if ex & (WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW):
            return True
        if ex & WS_EX_LAYERED:
            a, fl = ctypes.c_ubyte(255), W.DWORD(0)
            # UpdateLayeredWindow windows (no LWA_ALPHA) or low-alpha overlays don't solidly occlude
            if not _u.GetLayeredWindowAttributes(h, None, ctypes.byref(a), ctypes.byref(fl)) or not (fl.value & 2) or a.value < 200:
                return True
        if _class_name(h) in _SHELL_CLASSES or _is_cloaked(h):
            return True
        if not _u.GetWindowRect(h, ctypes.byref(r)) or r.right <= r.left or r.bottom <= r.top:
            return True
        if r.right <= x0 or r.left >= x1 or r.bottom <= y0 or r.top >= y1:
            return True
        for idx in list(uncovered):
            px, py = pts[idx]
            if r.left <= px < r.right and r.top <= py < r.bottom:
                uncovered.discard(idx)
        return bool(uncovered)

    _u.EnumWindows(_ENUMPROC(_cb), 0)
    return not uncovered


def _prev_non_overlay(target_hwnd, skip):
    """First visible sibling HWND strictly above `target_hwnd` in Z-order that is not one of our overlay windows."""
    seen = set()
    prev = _u.GetWindow(target_hwnd, GW_HWNDPREV)
    while prev and prev not in seen and len(seen) < 256:
        if prev not in skip and _u.IsWindowVisible(prev):
            return prev
        seen.add(prev)
        prev = _u.GetWindow(prev, GW_HWNDPREV)
    return 0


def _is_above(hwnd, target_hwnd):
    """Is `hwnd` anywhere above `target_hwnd` in Z-order?"""
    cur = _u.GetWindow(target_hwnd, GW_HWNDPREV)
    for _ in range(4096):
        if not cur or cur == hwnd:
            break
        cur = _u.GetWindow(cur, GW_HWNDPREV)
    return cur == hwnd


def _stack_above_target(hwnds_bottom_to_top, target_hwnd, all_overlay_hwnds):
    """Place `hwnds_bottom_to_top` immediately above `target_hwnd` in Z-order without stealing focus
    and without ever leaving them WS_EX_TOPMOST over a window that is not."""
    if not hwnds_bottom_to_top or not target_hwnd or not _u.IsWindow(target_hwnd):
        return
    # Fast-path: already stacked in the exact order right above target_hwnd (ignoring invisible IME windows)
    cur = target_hwnd
    aligned = True
    for h in hwnds_bottom_to_top:
        for _ in range(16):
            cur = _u.GetWindow(cur, GW_HWNDPREV)
            if not cur or _u.IsWindowVisible(cur):
                break
        if cur != h:
            aligned = False
            break
    if aligned:
        return
    target_top = _is_topmost(target_hwnd)
    for h in hwnds_bottom_to_top:
        if _is_topmost(h) != target_top:
            _u.SetWindowPos(h, -1 if target_top else -2, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
    prev = _prev_non_overlay(target_hwnd, all_overlay_hwnds)
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    top_to_bottom = list(reversed(hwnds_bottom_to_top))
    if prev and (target_top or not _is_topmost(prev)):
        anchor = prev
        for h in top_to_bottom:
            _u.SetWindowPos(h, anchor, 0, 0, 0, 0, flags)
            anchor = h
    else:
        anchor = -1 if target_top else 0
        for h in top_to_bottom:
            _u.SetWindowPos(h, anchor, 0, 0, 0, 0, flags)
            anchor = h
        if not target_top and not _is_above(hwnds_bottom_to_top[0], target_hwnd):
            # The target is the window in front: Windows puts what another process sends to HWND_TOP under it, and the
            # border was hidden just while the user looked at that window (the taskbar, always on top, is `prev` then).
            # Cycle our OWN overlay HWNDs TOPMOST -> NOTOPMOST (never touching target_hwnd).
            for h in hwnds_bottom_to_top:
                _u.SetWindowPos(h, -1, 0, 0, 0, 0, flags)
            for h in hwnds_bottom_to_top:
                _u.SetWindowPos(h, -2, 0, 0, 0, 0, flags)


# ---------- pure renderers (lazy numpy + PIL) ----------

@functools.lru_cache(maxsize=None)
def _font(weight, size):
    from PIL import ImageFont
    for name in ("seguisb.ttf", "segoeuib.ttf") if weight >= 600 else ("SegUIVar.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


def _grad(size, box, c0, c1, diag=False):
    from ._np import np
    from PIL import Image
    x0, y0, x1, y1 = box
    ya, yb = max(int(y0) - 2, 0), min(int(y1) + 3, size[1])
    xa, xb = (max(int(x0) - 2, 0), min(int(x1) + 3, size[0])) if diag else (0, size[0])
    out = Image.new("RGBA", size)
    if yb <= ya or xb <= xa:
        return out
    X, Y = np.arange(xa, xb, dtype=np.float32)[None, :], np.arange(ya, yb, dtype=np.float32)[:, None]
    if diag == "bbox":
        t = ((X - x0) / max(x1 - x0, 1) + (Y - y0) / max(y1 - y0, 1)) / 2
    else:
        t = ((X - x0) + (Y - y0)) / max((x1 - x0) + (y1 - y0), 1) if diag else (Y - y0) / max(y1 - y0, 1)
    t = np.clip(t, 0, 1)[..., None]
    px = np.rint(np.array(c0, np.float32) * (1 - t) + np.array(c1, np.float32) * t).astype(np.uint8)
    out.paste(Image.fromarray(np.ascontiguousarray(np.broadcast_to(px, (yb - ya, xb - xa, 4))), "RGBA"), (xa, ya))
    return out


def _mask(size, draw):
    from PIL import Image, ImageDraw
    m = Image.new("L", size)
    draw(ImageDraw.Draw(m))
    return m


def _paint(img, mask, fill, a=1.0):
    from PIL import Image, ImageChops
    box = mask.getbbox()
    if box is None:
        return
    m = mask.crop(box)
    layer = fill.crop(box) if isinstance(fill, Image.Image) else Image.new("RGBA", m.size, (*fill, 255))
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), m.point(lambda v: round(v * a))))
    img.alpha_composite(layer, box[:2])


def _sdf_dist(w, h, x0, y0, x1, y1, r):
    """Exact inward signed distance field (C1-smooth rounded corners, zero 45deg miter creases) for [x0:x1, y0:y1]."""
    from ._np import np
    xs = np.arange(x0, x1, dtype=np.float32)[None, :] + 0.5
    ys = np.arange(y0, y1, dtype=np.float32)[:, None] + 0.5
    hx, hy = w * 0.5, h * 0.5
    dx = np.abs(xs - hx) - (hx - r)
    dy = np.abs(ys - hy) - (hy - r)
    if r > 0:
        dist = r - np.where((dx > 0) & (dy > 0), np.hypot(np.maximum(dx, 0.0), np.maximum(dy, 0.0)), np.maximum(dx, dy))
    else:
        dist = -np.maximum(dx, dy)
    t = np.clip((xs + ys) / max(w + h, 1.0), 0.0, 1.0)
    return dist, t


def _sdf_edge_patch(w, h, x0, y0, x1, y1, scale, palette, radius):
    """Premultiplied BGRA bytes for sub-rect [x0, y0, x1, y1) of a WxH rounded gradient border + inner glow."""
    from ._np import np
    pw, ph = x1 - x0, y1 - y0
    if pw <= 0 or ph <= 0:
        return b""
    A, B = (np.array(c, np.float32) for c in (palette or PALETTES["claude"]))
    r = float(max(0.0, min(radius, w * 0.5, h * 0.5)))
    dist, t = _sdf_dist(w, h, x0, y0, x1, y1, r)
    out_aa = np.clip(dist + 0.5, 0.0, 1.0)
    la = 0.94 * out_aa * np.clip(LINE * scale - dist + 0.5, 0.0, 1.0)
    dm = np.maximum(dist, 0.0) / max(scale, 0.25)
    ga = np.where(dist >= -0.5, (0.34 * np.exp(-dm / 4.2) + 0.14 * np.exp(-dm / 11.0)) * np.clip((GLOW - dm) / 4.5, 0.0, 1.0), 0.0) * out_aa
    base_rgb = A + (B - A) * t[..., None]
    spec = (0.20 * np.clip(1.0 - np.abs(dist - 0.9 * scale) / max(0.9 * scale, 0.5), 0.0, 1.0)
            * np.power(1.0 - t, 1.35) * out_aa)[..., None]
    rim_rgb = np.minimum(base_rgb + (255.0 - base_rgb) * spec, 255.0)
    tot_a = la + ga * (1.0 - la)
    pre_rgb = rim_rgb * la[..., None] + base_rgb * (ga * (1.0 - la))[..., None]
    out = np.empty((ph, pw, 4), np.uint8)
    a8 = np.rint(np.clip(tot_a, 0.0, 1.0) * 255.0)
    out[..., 3] = a8
    for c in range(3):
        out[..., c] = np.minimum(np.rint(np.clip(pre_rgb[..., 2 - c], 0.0, 255.0)), a8)
    return out.tobytes()


def edge_strips(w, h, scale=1.0, palette=None, radius=None):
    """4 non-overlapping perimeter strips covering only the GLOW perimeter around a WxH window:
    dict[name] -> (dx, dy, sw, sh, premultiplied BGRA bytes). Hollow middle is untouched."""
    if w <= 0 or h <= 0:
        return {}
    pad = math.ceil(GLOW * scale)
    py = min(pad, max(1, h // 2))
    px = min(pad, max(1, w // 2))
    r = round(CORNER_R * scale) if radius is None else max(0, radius)
    pal = palette or PALETTES["claude"]
    strips = {"top": (0, 0, w, py, _sdf_edge_patch(w, h, 0, 0, w, py, scale, pal, r))}
    by = max(py, h - py)
    if h - by > 0:
        strips["bottom"] = (0, by, w, h - by, _sdf_edge_patch(w, h, 0, by, w, h, scale, pal, r))
    if by - py > 0:
        strips["left"] = (0, py, px, by - py, _sdf_edge_patch(w, h, 0, py, px, by, scale, pal, r))
        rx = max(px, w - px)
        if w - rx > 0:
            strips["right"] = (rx, py, w - rx, by - py, _sdf_edge_patch(w, h, rx, py, w, by, scale, pal, r))
    return strips


def _perimeter_frame(w, h, scale, palette, radius, band, layer_fn):
    from ._np import np
    A, B = (np.array(c, np.float32) for c in (palette or PALETTES["claude"]))
    out = np.zeros((h, w, 4), np.uint8)
    r = float(max(0.0, min(radius, w * 0.5, h * 0.5)))

    def fill(y0, y1, x0, x1):
        if y1 <= y0 or x1 <= x0:
            return
        dist, t = _sdf_dist(w, h, x0, y0, x1, y1, r)
        col, alpha = layer_fn(dist, t, A, B, scale)
        a8 = np.rint(np.clip(alpha, 0.0, 1.0) * 255.0)
        out[y0:y1, x0:x1, 3] = a8
        for c in range(3):
            out[y0:y1, x0:x1, c] = np.minimum(np.rint(col[..., 2 - c]), a8)

    r0, c0 = min(band, (h + 1) // 2), min(band, (w + 1) // 2)
    r1, c1 = max(h - band, r0), max(w - band, c0)
    fill(0, r0, 0, w), fill(r1, h, 0, w), fill(r0, r1, 0, c0), fill(r0, r1, c1, w)
    return out.tobytes()


def bloom_frame(w, h, scale=1.0, palette=None, radius=0):
    """Premultiplied BGRA of the inner ambient glow alone at full intensity."""
    from ._np import np
    def _glow(dist, t, A, B, sc):
        out_aa = np.clip(dist + 0.5, 0.0, 1.0)
        dm = np.maximum(dist, 0.0) / max(sc, 0.25)
        ga = np.where(dist >= -0.5, (0.34 * np.exp(-dm / 4.2) + 0.14 * np.exp(-dm / 11.0)) * np.clip((GLOW - dm) / 4.5, 0.0, 1.0), 0.0) * out_aa
        return (A + (B - A) * t[..., None]) * ga[..., None], ga
    return _perimeter_frame(w, h, scale, palette, radius, math.ceil(GLOW * scale), _glow)


def line_frame(w, h, scale=1.0, palette=None, radius=0):
    """Premultiplied BGRA of the luminous gradient edge line alone at full intensity."""
    from ._np import np
    def _line(dist, t, A, B, sc):
        out_aa = np.clip(dist + 0.5, 0.0, 1.0)
        la = 0.94 * out_aa * np.clip(LINE * sc - dist + 0.5, 0.0, 1.0)
        base = A + (B - A) * t[..., None]
        spec = (0.20 * np.clip(1.0 - np.abs(dist - 0.9 * sc) / max(0.9 * sc, 0.5), 0.0, 1.0)
                * np.power(1.0 - t, 1.35) * out_aa)[..., None]
        return np.minimum(base + (255.0 - base) * spec, 255.0) * la[..., None], la
    band = max(math.ceil((LINE + 1) * scale), math.ceil(max(0.0, radius)) + 2)
    return _perimeter_frame(w, h, scale, palette, radius, band, _line)


def _banner(scale, status, state, palette, animated=False, compact=False):
    """(RGBA image, margin, (dot_cx, dot_cy)): sleek frosted obsidian pill with subtle AI-tinted rim.
    animated=True leaves the acting/thinking dot out so the separate tiny dot window animates it at ~0% CPU.
    compact=True omits the Ctrl+Alt+Q chip group (for narrow windows)."""
    from ._np import np
    from PIL import Image, ImageChops, ImageFilter
    A, B = palette
    u = SS * scale
    L = lambda v: v * u
    brand, stat = _font(600, round(L(12))), _font(400, round(L(12)))
    label, chip_f = _font(400, round(L(10.5))), _font(600, round(L(10)))
    keys = (state != "stopped") and not compact
    chips = [max(L(16), chip_f.getlength(k) + L(8)) for k in KEYS]
    group = L(7) + label.getlength("Stop") + L(5) + sum(chips) + L(2.5) * len(chips)
    xb = L(28)                                                # padding 11 + dot box 10 + gap 7
    xs = xb + brand.getlength("winhands") + L(4.5)
    xd = xs + stat.getlength(status) + L(9)
    xg = xd + L(9)
    end = xg + group + L(5) if keys else xd - L(9) + L(13)
    m, ph, pw = round(PILL_MARGIN * scale), round(PILL_H * scale), math.ceil(end / SS)
    size = ((pw + 2 * m) * SS, (ph + 2 * m) * SS)
    X0, Y0, X1, Y1 = m * SS, m * SS, (m + pw) * SS, (m + ph) * SS
    cy, r = (Y0 + Y1) / 2, (Y1 - Y0) / 2
    box = (X0, Y0, X1 - 1, Y1 - 1)
    img, white, ink = Image.new("RGBA", size), (255, 255, 255), (245, 246, 250)
    pill = _mask(size, lambda d: d.rounded_rectangle(box, r, fill=255))
    # Soft AI-tinted ambient halo behind pill + crisp drop shadow (never bleeds under translucent pill)
    if keys:
        halo = _mask(size, lambda d: d.rounded_rectangle((X0, Y0, X1 - 1, Y1 - 1), r, fill=255))
        _paint(img, ImageChops.subtract(halo.filter(ImageFilter.GaussianBlur(5 * u)), pill), A, .16)
    for dy, blur, a in ((4, 10, .30), (1, 2, .26)):
        sh = _mask(size, lambda d: d.rounded_rectangle((X0, Y0 + L(dy), X1 - 1, Y1 - 1 + L(dy)), r, fill=255))
        _paint(img, ImageChops.subtract(sh.filter(ImageFilter.GaussianBlur(blur / 2 * u)), pill), (0, 0, 0), a)
    # Deep obsidian glass body
    _paint(img, pill, _grad(size, (0, Y0, 0, Y1), (0x16, 0x17, 0x1E, 236), (0x0D, 0x0E, 0x13, 242)))
    # Subtle AI-tinted gradient border outline (fuses pill visually with the window border)
    rim_col = _grad(size, box, (*A, 255), (*B, 255), diag=True) if keys else _grad(size, box, (*white, 255), (*white, 160), diag=True)
    _paint(img, _mask(size, lambda d: d.rounded_rectangle(box, r, outline=255, width=max(1, round(u)))), rim_col, .34 if keys else .14)
    # Subtle top specular highlight + AI sheen
    _paint(img, ImageChops.subtract(pill, ImageChops.offset(pill, 0, max(1, round(u)))), white, .08)
    t = np.linspace(0, 1, max(int(X1 - X0 - 2 * L(18)), 2))
    band = np.zeros((size[1], size[0]), np.float32)
    band[int(Y0):int(Y0 + max(1, u)), int(X0 + L(18)):int(X0 + L(18)) + len(t)] = np.sin(np.pi * t) ** 1.4
    _paint(img, Image.fromarray(np.rint(band * 255).astype(np.uint8), "L"), A if keys else white, .62 if keys else .16)

    def text(x, s, font, fill, a, anchor="ls"):
        asc, desc = font.getmetrics()
        _paint(img, _mask(size, lambda d: d.text((x, cy + (asc - desc) / 2), s, font=font, fill=255, anchor=anchor)), fill, a)

    dx, dr = X0 + L(11) + L(5), L(3.6)
    if state == "paused":
        for i in (0, 1):
            bx = dx - L(3.2) + i * L(4.2)
            _paint(img, _mask(size, lambda d: d.rounded_rectangle((bx, cy - L(4), bx + L(2.2), cy + L(4)), L(1.1), fill=255)), A)
    elif not (animated and state in ANIM_DOT):
        if state in ANIM_DOT:
            _paint(img, _mask(size, lambda d: d.ellipse((dx - L(5.8), cy - L(5.8), dx + L(5.8), cy + L(5.8)), fill=255)), A, .22)
        dot = (dx - dr, cy - dr, dx + dr, cy + dr)
        _paint(img, _mask(size, lambda d: d.ellipse(dot, fill=255)),
               (0x8B, 0x8F, 0x9C) if state == "stopped" else _grad(size, dot, (*A, 255), (*B, 255), diag=True))
    text(X0 + xb, "winhands", brand, ink, 1.0)
    text(X0 + xs, status, stat, ink, .74)
    if keys:
        _paint(img, _mask(size, lambda d: d.rectangle((X0 + xd, cy - L(6.5), X0 + xd + max(1, L(1)) - 1, cy + L(6.5) - 1), fill=255)), white, .12)
        gx, gh = X0 + xg, L(20)
        _paint(img, _mask(size, lambda d: d.rounded_rectangle((gx, cy - gh / 2, gx + group - 1, cy + gh / 2 - 1), gh / 2, fill=255)), white, .06)
        text(gx + L(7), "Stop", label, ink, .66)
        cx = gx + L(7) + label.getlength("Stop") + L(5)
        for k, cw in zip(KEYS, chips):
            chip = (cx, cy - L(7.5), cx + cw - 1, cy + L(7.5) - 1)
            _paint(img, _mask(size, lambda d: d.rounded_rectangle(chip, L(4), fill=255)),
                   _grad(size, (0, chip[1], 0, chip[3]), (*white, 34), (*white, 18)))
            _paint(img, _mask(size, lambda d: d.rounded_rectangle(chip, L(4), outline=255, width=max(1, round(u)))), white, .12)
            text(cx + cw / 2, k, chip_f, white, .88, "ms")
            cx += cw + L(2.5)
    out = img.resize((pw + 2 * m, ph + 2 * m), Image.Resampling.BOX)
    return out, m


def _dot_centre(m, scale=1.0):
    return m + 16 * scale, m + round(PILL_H * scale) / 2


def _dot_layer(scale, state, palette, t, m):
    """(RGBA image, (x, y)) of the acting/thinking status dot t s into its cycle (offset relative to banner)."""
    from PIL import Image
    if state not in ANIM_DOT:
        return None
    A, B = palette
    n = math.ceil(24 * scale)
    cx, cy = _dot_centre(m, scale)
    x0, y0 = int(round(cx - n / 2)), int(round(cy - n / 2))
    u, c = SS * scale, ((cx - x0) * SS, (cy - y0) * SS)
    size = (n * SS, n * SS)
    sc, al = (1.0, 1.0) if state == "acting" else dot_breath(t)
    disc = lambda rad: _mask(size, lambda d: d.ellipse((c[0] - rad * u, c[1] - rad * u, c[0] + rad * u, c[1] + rad * u), fill=255))
    img = Image.new("RGBA", size)
    if state == "acting":
        ps, pa = ping(t)
        _paint(img, disc(3.6 * ps), A, pa)
    _paint(img, disc(5.8 * sc), A, .22 * al)
    dr = 3.6 * sc
    dot = (c[0] - dr * u, c[1] - dr * u, c[0] + dr * u, c[1] + dr * u)
    _paint(img, disc(dr), _grad(size, dot, (*A, 255), (*B, 255), diag=True), al)
    return img.resize((n, n), Image.Resampling.BOX), (x0, y0)


def frame(w, h, scale=1.0, text="", palette=None, state="acting", radius=None):
    """Single-bitmap premultiplied BGRA preview of the window border + optional floating status pill."""
    from ._np import np
    A, B = palette or PALETTES["claude"]
    k = STATES[state]
    r = round(CORNER_R * scale) if radius is None else max(0, radius)
    out = np.zeros((h, w, 4), np.float32)
    if k > 0:
        for dx, dy, sw, sh, buf in edge_strips(w, h, scale, (A, B), r).values():
            arr = np.frombuffer(buf, np.uint8).reshape(sh, sw, 4).astype(np.float32) * k
            out[dy:dy + sh, dx:dx + sw, 0] = arr[..., 2]
            out[dy:dy + sh, dx:dx + sw, 1] = arr[..., 1]
            out[dy:dy + sh, dx:dx + sw, 2] = arr[..., 0]
            out[dy:dy + sh, dx:dx + sw, 3] = arr[..., 3] / 255.0
    if text:
        img, m = _banner(scale, text, state, (A, B), compact=(w < round(360 * scale)))
        px = np.asarray(img, np.float32)
        pa = px[..., 3:] / 255.0
        left, top = (w - (img.width - 2 * m)) // 2 - m, round(10 * scale) - m
        x0, y0, x1, y1 = max(left, 0), max(top, 0), min(left + img.width, w), min(top + img.height, h)
        if x1 > x0 and y1 > y0:
            s = (slice(y0, y1), slice(x0, x1))
            b = (slice(y0 - top, y1 - top), slice(x0 - left, x1 - left))
            out[s] = np.concatenate([px[b][..., :3] * pa[b], pa[b]], -1) + out[s] * (1.0 - pa[b])
    res = np.empty((h, w, 4), np.uint8)
    res[..., 3] = np.rint(np.clip(out[..., 3], 0.0, 1.0) * 255.0)
    for c in range(3):
        res[..., c] = np.minimum(np.rint(np.clip(out[..., 2 - c], 0.0, 255.0)), res[..., 3])
    return res.tobytes()


def _arrow(u, s=1.0):
    from ._np import np
    raw = []
    for cmd, *v in ARROW:
        if cmd == "C":
            p0, p1, p2, p3 = raw[-1], v[0:2], v[2:4], v[4:6]
            raw += [tuple((1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t ** 2 * c + t ** 3 * e
                          for a, b, c, e in zip(p0, p1, p2, p3)) for t in np.linspace(0, 1, 9)[1:]]
        else:
            raw.append(tuple(v))
    return [((HOT[0] + (x - HOT[0]) * s) * u, (HOT[1] + (y - HOT[1]) * s) * u) for x, y in raw]


TRAIL = math.hypot(31, 11)


def _ease(t, x1=.2, y1=.7, x2=.2, y2=1.0):
    lo, hi = 0.0, 1.0
    for _ in range(30):
        s = (lo + hi) / 2
        lo, hi = (s, hi) if 3 * (1 - s) ** 2 * s * x1 + 3 * (1 - s) * s * s * x2 + s ** 3 < t else (lo, s)
    s = (lo + hi) / 2
    return 3 * (1 - s) ** 2 * s * y1 + 3 * (1 - s) * s * s * y2 + s ** 3


# ---------- animation timing (pure) ----------

CURVES = {"ease-in-out": (.42, 0, .58, 1), "ease-out": (0, 0, .58, 1), "breath": (.45, 0, .55, 1),
          "ping": (0, 0, .2, 1), "click": (.2, .7, .2, 1)}
CLICK_CYCLE, CLICK_LIFE, TRAIL_HOLD = 1.8, .45, .12
DOT_FRAMES = 24                                 # pre-baked cycle sprites: smooth 15-17 fps dot pulse, ~0% CPU


def ease(t, curve="ease-in-out"):
    return 0.0 if t <= 0 else 1.0 if t >= 1 else _ease(t, *CURVES[curve])


def alternate(t, period):
    p = (t % (2 * period)) / period
    return p if p <= 1 else 2 - p


def breath(t):
    """Smooth breathing multiplier: .80 <-> 1.00 over 2.8s each way."""
    return .80 + .20 * ease(alternate(t, 2.8), "breath")


def halo_breath(t):
    return .55 + .45 * ease(alternate(t, 3.2))


def ping(t):
    e = ease((t % 1.6) / 1.6, "ping")
    return 1 + 1.6 * e, .55 * (1 - e)


def dot_breath(t):
    e = ease(1 - abs(2 * ((t % 1.4) / 1.4) - 1))
    return .8 + .2 * e, .45 + .55 * e


def edge_levels(state, t):
    k = STATES[state]
    return k, (k * breath(t) if state == "acting" else k)


def stop_phase(t):
    """(edge multiplier, banner alpha, banner rise px, done): crisp 280ms edge fade, 1.1s banner hold, 220ms rise."""
    p = ease((t - 1.1) / .22, "ease-out")
    return 1 - ease(t / .28, "ease-out"), 1 - p, 7 * p, t >= 1.32


def click_progress(elapsed):
    return elapsed / CLICK_CYCLE if elapsed < CLICK_LIFE else None


def moving(now, last_move):
    return last_move is not None and now - last_move < TRAIL_HOLD


def cursor_frame(scale=1.0, palette=None, motion=None, click=None, halo=1.0, arrow=True):
    from ._np import np
    from PIL import Image
    A, B = palette or PALETTES["claude"]
    u, n = SS * scale, round(64 * scale)
    size = (n * SS, n * SS)
    hx, hy = HOT[0] * u, HOT[1] * u
    X, Y = np.meshgrid(np.arange(size[0]) + .5 - hx, np.arange(size[1]) + .5 - hy)
    img = Image.new("RGBA", size)
    L8 = lambda a: Image.fromarray(np.rint(a * 255).astype(np.uint8), "L")
    R, am = (16, .6) if motion else (20, 1.0)
    _paint(img, L8(np.interp(np.hypot(X, Y) / u, [0, .45 * R, R], [.32, .12, 0]) * am * halo), A)
    if motion and any(motion):
        vx, vy = np.array(motion, float) / math.hypot(*motion)
        rx, ry = X / u + vx, Y / u + vy
        tt = 1 + (rx * vx + ry * vy) / TRAIL
        _paint(img, L8(np.where((tt >= 0) & (tt <= 1) & (np.abs(-rx * vy + ry * vx) <= 1.6 * tt), .5 * tt, 0)), A)
    c = click
    if c is not None:
        rr = 22 * (.2 + .8 * _ease(min(c / .25, 1))) * u
        _paint(img, _mask(size, lambda d: d.ellipse((hx - rr, hy - rr, hx + rr, hy + rr), outline=255, width=max(1, round(1.5 * u)))),
               A, np.interp(c, [0, .03, .25, 1], [0, .85, 0, 0]))
        _paint(img, _mask(size, lambda d: d.ellipse((hx - 8 * u, hy - 8 * u, hx + 8 * u, hy + 8 * u), fill=255)),
               A, np.interp(c, [0, .03, .20, 1], [0, .35, 0, 0]))
    if arrow:
        pts = _arrow(u, 1.0 if c is None else np.interp(c, [0, .03, .12, 1], [1, .9, 1, 1]))
        sh = [(x, y + 1.2 * u) for x, y in pts]
        _paint(img, _mask(size, lambda d: d.polygon(sh, fill=255)), (0, 0, 0), .28)
        _paint(img, _mask(size, lambda d: d.line(sh + sh[:1], fill=255, width=round(3 * u), joint="curve")), (0, 0, 0), .14)
        xs, ys = zip(*pts)
        _paint(img, _mask(size, lambda d: d.polygon(pts, fill=255)), _grad(size, (min(xs), min(ys), max(xs), max(ys)), (*A, 255), (*B, 255), diag="bbox"))
        _paint(img, _mask(size, lambda d: d.line(pts + pts[:1], fill=255, width=round(1.5 * u), joint="curve")), (250, 250, 251))
    return n, n, img.resize((n, n), Image.Resampling.BOX).tobytes("raw", "BGRa"), (round(HOT[0] * scale), round(HOT[1] * scale))


def _layered(topmost=False):
    """Hidden click-through, never-activated, capture-excluded popup (non-topmost by default)."""
    ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | (WS_EX_TOPMOST if topmost else 0)
    h = _u.CreateWindowExW(ex, "Static", None, 0x80000000, 0, 0, 0, 0, None, None, None, None)
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    _u.SetWindowDisplayAffinity(h, WDA_EXCLUDEFROMCAPTURE)
    return h


def _ulw_alpha(hwnd, alpha):
    return bool(_u.UpdateLayeredWindow(hwnd, None, None, None, None, None, 0, (ctypes.c_ubyte * 4)(0, 0, alpha, 1), 2))


class _Layer:
    """One layered window with a persistent GDI DIBSection reused across paints (zero per-frame GDI churn)."""
    def __init__(self, topmost=False):
        self.h = _layered(topmost=topmost)
        self.box = self.buf = None
        self.alpha = 255
        self.shown = False
        self._mdc = self._bmp = self._old = self._bits = None
        self._dib_size = (0, 0)

    def _ensure_dib(self, sdc, w, h):
        if self._dib_size == (w, h) and self._mdc and self._bmp and self._bits:
            return
        self._free_dib()
        mdc = _g.CreateCompatibleDC(sdc)
        bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32)
        bits = W.LPVOID()
        bmp = _g.CreateDIBSection(mdc, ctypes.byref(bi), 0, ctypes.byref(bits), None, 0)
        if not bmp or not bits:
            if bmp:
                _g.DeleteObject(bmp)
            _g.DeleteDC(mdc)
            raise ctypes.WinError(ctypes.get_last_error())
        old = _g.SelectObject(mdc, bmp)
        self._mdc, self._bmp, self._old, self._bits, self._dib_size = mdc, bmp, old, bits, (w, h)

    def _free_dib(self):
        if self._mdc:
            if self._old:
                _g.SelectObject(self._mdc, self._old)
            if self._bmp:
                _g.DeleteObject(self._bmp)
            _g.DeleteDC(self._mdc)
        self._mdc = self._bmp = self._old = self._bits = None
        self._dib_size = (0, 0)

    def paint(self, x, y, w, h, buf, alpha=255):
        if w <= 0 or h <= 0 or not buf:
            return
        a = max(0, min(255, round(alpha)))
        sdc = _u.GetDC(None)
        try:
            self._ensure_dib(sdc, w, h)
            ctypes.memmove(self._bits, buf, len(buf))
            blend = (ctypes.c_ubyte * 4)(0, 0, a, 1)
            ok = _u.UpdateLayeredWindow(
                self.h, sdc, ctypes.byref(W.POINT(int(x), int(y))), ctypes.byref(W.SIZE(int(w), int(h))),
                self._mdc, ctypes.byref(W.POINT()), 0, blend, 2,
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _u.ReleaseDC(None, sdc)
        self.box, self.buf, self.alpha = (int(x), int(y), int(w), int(h)), buf, a

    def fade(self, a):
        a = max(0, min(255, round(a)))
        if self.buf is not None and a != self.alpha:
            if not _ulw_alpha(self.h, a):
                self.paint(*self.box, self.buf, a)
            else:
                self.alpha = a

    def move(self, x, y, top=False):
        x, y = int(x), int(y)
        if self.box and (x, y) != self.box[:2]:
            _u.SetWindowPos(self.h, -1 if top else 0, x, y, 0, 0, (SWP_NOSIZE | SWP_NOACTIVATE) if top else (SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOZORDER))
            self.box = (x, y, *self.box[2:])

    def show(self):
        if not self.shown:
            _u.ShowWindow(self.h, 4)  # SW_SHOWNOACTIVATE
            self.shown = True

    def hide(self):
        if self.shown:
            _u.ShowWindow(self.h, 0)
            self.shown = False

    def destroy(self):
        self.hide()
        self._free_dib()
        if self.h:
            _u.DestroyWindow(self.h)
            self.h = None


ANGLES = [(math.cos(i * math.pi / 8), math.sin(i * math.pi / 8)) for i in range(16)]
TICK = 33                                       # ms between animation frames when visible
IDLE_POLL = 180                                 # ms lightweight check when target is ghosted/occluded


def cursor_mode_kwargs(mode):
    if mode[0] == "move":
        return {"motion": ANGLES[mode[1]]}
    if mode[0] == "click":
        return {"click": mode[1] * TICK / 1000 / CLICK_CYCLE}
    return {"halo": 0}


class Overlay:
    """Window-scoped AI overlay: 4 thin rounded gradient border strips + floating status pill + tiny animated
    status dot + virtual agent cursor, stacked directly above the target window (non-TOPMOST).

    Public methods are thread-safe and post messages to the dedicated overlay Win32 thread."""

    def __init__(self, text=None, provider="claude", state="acting"):
        self.text, self.hwnd, self.error, self.painted = text, None, None, None
        self.provider = provider if provider in PALETTES else "claude"
        self.state = state if state in STATES else "acting"
        self.cursor_only = not border_enabled()
        self.cur, self.hot, self.pos, self.target, self.scale = None, (0, 0), None, 0, 1.0
        self.windows, self.layers, self.cache = (), {}, {}
        self._st, self._prov = self.state, self.provider
        self.active = False                     # task is active (may be hidden right now if target is ghosted/occluded)
        self.visible = False                    # overlay layers currently shown on screen
        self.t_show, self.levels = 0.0, (0.0, 0.0)
        self.stop_t0, self.stop_from = None, (0.0, 0.0)
        self.t_click = self.t_move = self.last_xy = None
        self.angle, self.cmode, self.cpos, self.bkey, self.hkey = 0, None, (0, 0), None, None
        self._dot_key, self._dot_idx = None, -1
        self._edge_geom, self._edge_pos = None, None
        self._occ_cache = (0, 0.0, False)       # (hwnd, timestamp, occluded)
        self.mon, self.mscale = (0, 0, 0, 0), 1.0
        self.locate, self.t_locate = None, 0.0  # locate() -> target hwnd (set by server)
        self.gate = None                        # gate(pos) -> may cursor show there (set by server)
        self.window_gate = None                 # window_gate(hwnd) -> may border/pill show on hwnd (set by server)
        self._timer_ms = 0
        self.warmed = False
        self.ready = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="winhands-overlay").start()

    def _post(self, msg, w=0, l=0):
        if self.hwnd:
            _u.PostMessageW(self.hwnd, msg, w, l)

    def show(self, hwnd=0):
        """Attach overlay to `hwnd` (shown immediately when visible on screen, silently hidden while ghosted/covered)."""
        self._post(WM_APP, 1, hwnd or 0)

    def hide(self, linger=0.0):
        """Hide immediately (linger=0), or after `linger` seconds unless show() arrives first."""
        self._post(WM_APP, 0, max(0, round(linger * 1000)))

    def point(self, x, y):
        """Move the virtual agent cursor to screen (x, y)."""
        self.pos = (int(x), int(y))
        self._post(WM_APP + 1)

    def click(self):
        """Play the cursor's click ripple (450 ms)."""
        self.t_click = time.monotonic()
        self._post(WM_APP + 3)

    def set_provider(self, provider):
        """Recolour border, pill, and cursor for an MCP client (claude orange, antigravity blue, codex gray)."""
        if provider in PALETTES and provider != self.provider:
            self.provider = provider
            self._post(WM_APP + 2)

    def set_state(self, state):
        """Switch status pill and border intensity: acting, thinking, paused, or stopped."""
        if state in STATES and state != self.state:
            self.state = state
            self._post(WM_APP + 2)

    def notify_visibility(self):
        """Wake overlay thread immediately when target window is summoned, revealed, minimized, or closed."""
        self._post(WM_APP + 4)

    def warm(self):
        """Get the drawing ready in the overlay thread before the first task needs it. Loading numpy and Pillow takes
        0.3 s, and several seconds on a busy disk: a short first task ended before its badge could show (~17 MB)."""
        if not self.warmed:
            self.warmed = True
            self._post(WM_APP + 5)

    def close(self):
        """Stop the overlay thread and release all HWNDs and GDI DIBSections cleanly."""
        self._post(0x0012)  # WM_QUIT

    # ---- overlay thread ----

    def _set_anim_timer(self, ms):
        if ms != self._timer_ms and self.hwnd:
            if ms <= 0:
                _u.KillTimer(self.hwnd, 2)
            else:
                _u.SetTimer(self.hwnd, 2, ms, None)
            self._timer_ms = ms

    def _may_show(self):
        """Server gate for the virtual cursor at self.pos."""
        gate = getattr(self, "gate", None)
        if gate is None:
            return True
        try:
            return bool(gate(self.pos))
        except Exception:
            return False

    def _may_show_window(self, hwnd):
        """Server gate for border/pill on `hwnd` (False when silent mode or hwnd is in Ghost Mode)."""
        wgate = getattr(self, "window_gate", None)
        if wgate is None:
            return True
        try:
            return bool(wgate(hwnd))
        except Exception:
            return False

    def _resolve_target_bounds(self, force_occ=False):
        """Returns (hwnd, (x, y, x1, y1), scale, radius) if the target window is visible on screen, else None."""
        h = self.target
        if not h or not _u.IsWindow(h):
            return None
        if not self._may_show_window(h):
            return None
        if not _u.IsWindowVisible(h) or _u.IsIconic(h) or _is_cloaked(h):
            return None
        bounds = _window_bounds(h)
        if not bounds:
            return None
        x0, y0, x1, y1 = bounds
        if x1 - x0 < 32 or y1 - y0 < 32:
            return None
        vx0, vy0, vx1, vy1 = _virtual_bounds()
        # Reject off-screen or 1px edge-parked ghost coordinates
        if x0 < -10000 or x1 <= vx0 + 4 or x0 >= vx1 - 4 or y1 <= vy0 + 4 or y0 >= vy1 - 4:
            return None
        # Fast-path: foreground window cannot be occluded by non-topmost apps; throttle EnumWindows to 150ms
        fg = _u.GetForegroundWindow()
        if fg != h:
            now = time.monotonic()
            ch, ct, cocc = getattr(self, "_occ_cache", (0, 0.0, False))
            if force_occ or ch != h or now - ct > 0.15:
                cocc = _is_occluded(h, bounds, self.windows)
                self._occ_cache = (h, now, cocc)
            if cocc:
                return None
        mon_rect, scale = monitor(h)
        self.mon, self.mscale = (mon_rect[0], mon_rect[1], mon_rect[2] - mon_rect[0], mon_rect[3] - mon_rect[1]), scale
        zoomed = bool(_u.IsZoomed(h))
        if zoomed:
            # Clamp invisible -8px resize margins if DWM extended frame bounds fell back to GetWindowRect
            x0, y0 = max(x0, mon_rect[0]), max(y0, mon_rect[1])
            x1, y1 = min(x1, mon_rect[2]), min(y1, mon_rect[3])
            bounds = (x0, y0, x1, y1)
        radius = 0 if zoomed else round(CORNER_R * scale)
        return h, bounds, scale, radius

    def _sync_scale(self, where):
        _, sc = monitor(where)
        if sc != self.scale:
            self.scale = sc
            self.hot = (round(HOT[0] * sc), round(HOT[1] * sc))
            self.cmode = self.hkey = None

    def _hide_visuals(self):
        """Hide all visual layers while keeping `self.active` intact (e.g. while target is ghosted/occluded)."""
        self.visible = False
        self.cmode = None
        for layer in self.layers.values():
            layer.hide()

    def _place_edges(self, bounds, scale, radius, alpha_byte):
        """Paint or move the 4 thin gradient border strips to hug `bounds`."""
        x0, y0, x1, y1 = bounds
        w, h = x1 - x0, y1 - y0
        geom_key = (w, h, round(scale, 3), radius, self._prov)
        L = self.layers
        if geom_key != self._edge_geom:
            strips = edge_strips(w, h, scale, PALETTES[self._prov], radius)
            for name in _EDGE_NAMES:
                if name in strips:
                    dx, dy, sw, sh, buf = strips[name]
                    L[name].paint(x0 + dx, y0 + dy, sw, sh, buf, alpha_byte)
                    L[name].show()
                else:
                    L[name].hide()
            self._edge_geom = geom_key
            self._edge_pos = (x0, y0)
        else:
            if (x0, y0) != self._edge_pos:
                ox, oy = self._edge_pos
                ddx, ddy = x0 - ox, y0 - oy
                for name in _EDGE_NAMES:
                    if L[name].box:
                        L[name].move(L[name].box[0] + ddx, L[name].box[1] + ddy)
                self._edge_pos = (x0, y0)
            for name in _EDGE_NAMES:
                if L[name].box:
                    L[name].fade(alpha_byte)
                    L[name].show()

    def _banner_base(self, scale, compact):
        text = STATUS[self._st] if self.text is None else self.text
        key = ("banner", round(scale, 3), text, self._st, self._prov, bool(compact))
        if key not in self.cache:
            img, m = _banner(scale, text, self._st, PALETTES[self._prov],
                             animated=self._st in ANIM_DOT, compact=compact)
            self.cache[key] = (img.width, img.height, m, img.tobytes("raw", "BGRa"))
        return key, self.cache[key]

    def _warm(self):
        if not self.cursor_only:
            _, (_, _, m, _) = self._banner_base(self.scale, False)
            if self._st in ANIM_DOT:
                self._dot_sprites(self.scale, self._st, m)

    def _dot_sprites(self, scale, state, m):
        key = ("dot_sprites", round(scale, 3), state, self._prov)
        if key not in self.cache:
            period = 1.6 if state == "acting" else 1.4
            frames = []
            for i in range(DOT_FRAMES):
                im, off = _dot_layer(scale, state, PALETTES[self._prov], (i / DOT_FRAMES) * period, m)
                frames.append((im.width, im.height, off, im.tobytes("raw", "BGRa")))
            self.cache[key] = (period, frames)
        return self.cache[key]

    def _draw_banner(self, bounds, scale, t, alpha, rise):
        x0, y0, x1, _ = bounds
        w = x1 - x0
        compact = w < round(360 * scale)
        key, (bw, bh, m, buf) = self._banner_base(scale, compact)
        # Tuck cleanly inside the top-center of the target window (never floats into neighboring windows)
        top_y = y0 + round(8 * scale)
        bx = x0 + (w - (bw - 2 * m)) // 2 - m
        by = top_y - round(rise * scale) - m
        ban, dot = self.layers["banner"], self.layers["dot"]
        a8 = max(0, min(255, round(255 * alpha)))
        if key != self.bkey:
            ban.paint(bx, by, bw, bh, buf, a8)
            self.bkey = key
        else:
            ban.move(bx, by)
            ban.fade(a8)
        ban.show()
        if self._st in ANIM_DOT and self.stop_t0 is None:
            period, sprites = self._dot_sprites(scale, self._st, m)
            idx = int(((t % period) / period) * DOT_FRAMES) % DOT_FRAMES
            dw, dh, (ox, oy), dbuf = sprites[idx]
            dx, dy = bx + ox, by + oy
            dkey = (key, idx)
            if dkey != self._dot_key:
                dot.paint(dx, dy, dw, dh, dbuf, a8)
                self._dot_key = dkey
            else:
                dot.move(dx, dy)
                dot.fade(a8)
            dot.show()
        else:
            dot.hide()
            self._dot_key = None

    def _cursor_bitmap(self, mode):
        key = ("cursor", mode, round(self.scale, 3), self._prov)
        if key not in self.cache:
            self.cache[key] = cursor_frame(self.scale, PALETTES[self._prov], **cursor_mode_kwargs(mode))
        return self.cache[key]

    def _hide_cursor(self):
        self.layers["halo"].hide()
        self.layers["arrow"].hide()
        self.cmode = None

    def _step_cursor(self, now):
        if self.pos is None:
            return False
        gx, gy = self.pos
        if gx < -10000 or not self._may_show():
            self._hide_cursor()
            self.last_xy = None
            return False
        self._sync_scale((gx, gy))
        if self.last_xy is None:
            self.last_xy = (gx - 48, gy - 32)
        lx, ly = self.last_xy
        dx, dy = gx - lx, gy - ly
        dist = abs(dx) + abs(dy)
        if dist > 2:
            nx, ny = (gx, gy) if dist <= 8 else (round(lx + dx * 0.45), round(ly + dy * 0.45))
            self.t_move = now
            self.angle = round(math.atan2(dy, dx) / (math.pi / 8)) % 16
            if self.t_click and 0 <= now - self.t_click < 0.08:
                self.t_click = now + 0.03
        else:
            nx, ny = gx, gy
        self.last_xy, self.cpos = (nx, ny), (nx - self.hot[0], ny - self.hot[1])
        for k in ("halo", "arrow"):
            self.layers[k].move(*self.cpos)
        return True

    def _draw_cursor(self, now, t):
        if not self.pos or self.pos[0] < -10000 or self.last_xy is None:
            return
        L, el = self.layers, now - self.t_click if self.t_click and now >= self.t_click else CLICK_LIFE
        if click_progress(el) is not None:
            mode = ("click", int(el * 1000 / TICK))
        elif moving(now, self.t_move):
            mode = ("move", self.angle)
        else:
            mode = ("idle",)
        if mode != self.cmode:
            self.cmode = mode
            w, h, buf, _ = self._cursor_bitmap(mode)
            L["arrow"].paint(*self.cpos, w, h, buf)
            if mode == ("idle",):
                hk = ("halo", round(self.scale, 3), self._prov)
                if self.hkey != hk:
                    self.cache.setdefault(hk, cursor_frame(self.scale, PALETTES[self._prov], arrow=False))
                    hw, hh, hbuf, _ = self.cache[hk]
                    L["halo"].paint(*self.cpos, hw, hh, hbuf, round(255 * halo_breath(t)))
                    self.hkey = hk
                else:
                    L["halo"].move(*self.cpos)
                L["halo"].show()
            else:
                L["halo"].hide()
            L["arrow"].show()
        if mode == ("idle",):
            L["halo"].fade(255 * halo_breath(t))

    def _restack(self, target_hwnd):
        shown = [self.layers[k].h for k in _LAYER_ORDER if self.layers[k].shown]
        if shown and target_hwnd:
            _stack_above_target(shown, target_hwnd, self.windows)

    def _tick(self):
        if not self.active:
            return
        now = time.monotonic()
        t, L = now - self.t_show, self.layers
        if self.locate and now - self.t_locate > 0.15:
            self.t_locate = now
            try:
                loc = self.locate()
                if isinstance(loc, int) and loc:
                    self.target = loc
            except Exception:
                pass
        if getattr(self, "cursor_only", False):
            for k in (*_EDGE_NAMES, "banner", "dot"):
                L[k].hide()
            if self.stop_t0 is not None or not self._may_show():
                self._hide_visuals()
                self._set_anim_timer(IDLE_POLL if self.stop_t0 is None else 0)
                if self.stop_t0 is not None:
                    self._hide()
                return
            self.visible = True
            self._set_anim_timer(TICK)
            if self._step_cursor(now):
                self._draw_cursor(now, t)
                self._restack(self.target)
            return
        # Window-scoped border + pill + cursor
        resolved = self._resolve_target_bounds()
        if resolved is None:
            if self.visible:
                self._hide_visuals()
            if self.stop_t0 is not None:
                return self._hide()
            self._set_anim_timer(IDLE_POLL)
            return
        target_h, bounds, scale, radius = resolved
        just_shown = not self.visible
        if just_shown:
            self.t_show = now
            t = 0.0
            self.bkey = self._dot_key = self.cmode = None
        self._set_anim_timer(TICK)
        if self.stop_t0 is not None:
            edge, alpha, rise, done = stop_phase(now - self.stop_t0)
            if done:
                return self._hide()
            kb = self.stop_from[1] * edge
        else:
            kl, kb = edge_levels(self._st, t)
            alpha, rise = 1.0, 0.0
            self.levels = (kl, kb)
        self._place_edges(bounds, scale, radius, round(255 * kb))
        self._draw_banner(bounds, scale, t, alpha, rise)
        if self.stop_t0 is None and self._step_cursor(now):
            self._draw_cursor(now, t)
        else:
            self._hide_cursor()
        self._restack(target_h)
        self.visible = True

    def _show(self, target):
        h = self.hwnd
        _u.KillTimer(h, 1)
        if target:
            self.target = target
        if not self.active:
            self.active, self.t_show, self.stop_t0 = True, time.monotonic(), None
            if self._st == "stopped":
                self.stop_t0, self.stop_from = self.t_show, (0.0, 0.0)
        elif self._st != "stopped":
            self.stop_t0 = None
        self._tick()

    def _hide(self):
        if self.hwnd:
            _u.KillTimer(self.hwnd, 1)
        self._set_anim_timer(0)
        self.active = self.visible = False
        self.stop_t0 = self.cmode = self.last_xy = self.t_move = self.bkey = self._dot_key = None
        for layer in self.layers.values():
            layer.hide()

    def _moved(self):
        if self.pos is not None:
            x, y = self.pos
        else:
            p = W.POINT()
            x, y = (p.x, p.y) if _u.GetCursorPos(ctypes.byref(p)) else (0, 0)
            self.pos = (x, y)
        if not self._may_show():
            self._hide_cursor()
            if getattr(self, "cursor_only", False) and self.visible:
                self._hide()
            return
        if not self.active:
            self._show(self.target)
        if self.stop_t0 is not None:
            return
        now = time.monotonic()
        if self._step_cursor(now):
            self._draw_cursor(now, now - self.t_show)
            self._restack(self.target)

    def _sync(self):
        if self.provider != self._prov:
            self._prov = self.provider
            self._edge_geom = self.bkey = self._dot_key = self.cmode = self.hkey = None
            self.cache.clear()
        if self.state != self._st:
            self._st, self.cmode, self.bkey, self._dot_key = self.state, None, None, None
            if self.state == "stopped" and self.visible:
                self.stop_t0, self.stop_from = time.monotonic(), self.levels
                self._hide_cursor()
            elif self.state == "stopped":
                self._hide()
                return
            else:
                self.stop_t0 = None
        if self.active:
            self._tick()

    def _run(self):
        try:
            L = self.layers = {k: _Layer(topmost=False) for k in _LAYER_ORDER}
            self.scale = monitor(0)[1]
            self.hot = (round(HOT[0] * self.scale), round(HOT[1] * self.scale))
            self.windows = tuple(layer.h for layer in L.values())
            self.hwnd, self.cur = L["top"].h, L["arrow"].h
        except Exception as e:
            self.error = repr(e)
            return
        finally:
            self.ready.set()
        h, msg = self.hwnd, W.MSG()
        while _u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            try:
                m = msg.message
                if m == WM_TIMER and msg.hWnd == h:
                    if msg.wParam == 1:
                        self._hide()
                    else:
                        self._tick()
                elif m == WM_APP:
                    if msg.wParam:
                        self._show(msg.lParam)
                    elif msg.lParam > 0:
                        if self.active:
                            _u.SetTimer(h, 1, msg.lParam, None)
                    else:
                        self._hide()
                elif m == WM_APP + 1:
                    self._moved()
                elif m == WM_APP + 2:
                    self._sync()
                elif m == WM_APP + 3:
                    if self.active:
                        self._tick()
                elif m == WM_APP + 5:
                    self._warm()
                elif m == WM_APP + 4:
                    self._occ_cache = (0, 0.0, False)
                    if self.active:
                        self._tick()
                else:
                    _u.DispatchMessageW(ctypes.byref(msg))
            except Exception as e:
                self.error = repr(e)
        for layer in self.layers.values():
            try:
                layer.destroy()
            except Exception:
                pass

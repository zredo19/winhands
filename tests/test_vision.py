import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from types import SimpleNamespace
import numpy as np
import pytest
from PIL import Image
from winhands import input_policy, vision
from winhands.vision import (tokens, fit, Shot, montage_layout, montage, changed, color_blobs,
                    format_ocr, grid, marks)


def test_tokens_28px_patches():
    assert tokens(1920, 1080) == 2691 and tokens(1456, 819) == 1560 and tokens(28, 28) == 1


def test_fit_downscales_long_edge():
    assert fit(1920, 1080, 1280) == (1280, 720, 1.5)
    assert fit(800, 600, 1280) == (800, 600, 1.0)


def test_shot_maps_image_to_screen_with_scale_margin_and_origin():
    s = Shot(id=1, box=(-1920, 0, 0, 1080), scale=1.5, margin=22, size=(1302, 742))
    assert s.to_screen(22, 22) == (-1920, 0)                 # top-left of content
    assert s.to_screen(22 + 100, 22 + 10) == (-1770, 15)
    assert s.contains_screen(-1000, 500) and not s.contains_screen(10, 10)


def test_montage_layout_tiles_are_multiples_of_28():
    cols, (tw, th) = montage_layout(4, 1920, 1080)
    assert cols == 2 and tw % 28 == 0 and th % 28 == 0 and cols * tw <= 1344
    cols9, _ = montage_layout(9, 1920, 1080)
    assert cols9 == 3


def test_montage_image_size():
    frames = [Image.new("RGB", (1920, 1080), (i * 20, 0, 0)) for i in range(4)]
    m = montage(frames, [f"#{i}" for i in range(4)])
    cols, (tw, th) = montage_layout(4, 1920, 1080)
    assert m.size == (cols * tw, 2 * th)


def test_changed_counts_cells_and_bbox():
    a = np.zeros((1080, 1920, 3), np.uint8)
    b = a.copy()
    b[400:480, 800:960] = 255                                   # a "dialog" appears
    cells, bbox = changed(a, b)
    assert cells > 0 and bbox[0] <= 800 and bbox[2] >= 960 and bbox[1] <= 400 and bbox[3] >= 480
    assert changed(a, a.copy()) == (0, None)


def test_color_blobs_finds_red_target_centroid():
    arr = np.full((600, 800, 3), 255, np.uint8)
    yy, xx = np.ogrid[:600, :800]
    arr[(xx - 500) ** 2 + (yy - 300) ** 2 <= 28 ** 2] = (255, 0, 0)
    arr[10:14, 10:14] = (250, 5, 5)                             # tiny noise blob, below min_px
    blobs = color_blobs(arr, (255, 0, 0), tol=40, min_px=50)
    assert len(blobs) == 1 and abs(blobs[0][0] - 500) <= 1 and abs(blobs[0][1] - 300) <= 1


def test_format_ocr_lines_in_screen_coords():
    lines = [("Play Game", [("Play", (10, 20, 50, 40)), ("Game", (60, 20, 110, 40))])]
    out = format_ocr(lines, origin=(100, 200))
    assert out == [("Play Game", (110, 220, 210, 240))]


def test_grid_and_marks_render_without_error():
    img = Image.new("RGB", (400, 300), (240, 240, 240))
    g = grid(img, step=100, origin=(0, 0), scale=1.0)
    assert g.size == (422, 322)
    m = marks(img, [(1, (10, 10, 60, 40)), (2, (100, 100, 180, 140))])
    assert m.size == img.size


def test_region_capture_crops_covered_target_window(monkeypatch):
    from winhands import vision
    win = Image.new("RGB", (200, 200), (255, 0, 0))
    monkeypatch.setattr(vision, "cover", lambda region: 123)
    monkeypatch.setattr(vision, "grab_window", lambda h: (win, (100, 100, 300, 300)))
    monkeypatch.setattr(vision, "_screen", lambda region: (_ for _ in ()).throw(AssertionError("screen used")))
    img = vision.grab_img((150, 150, 160, 170))
    assert img.size == (10, 20) and img.getpixel((0, 0)) == (255, 0, 0)


def test_region_capture_uses_screen_when_target_is_visible(monkeypatch):
    from winhands import vision
    monkeypatch.setattr(vision, "cover", lambda region: None)
    monkeypatch.setattr(vision, "_screen", lambda region: Image.new("RGB", (5, 5), (0, 0, 255)))
    assert vision.grab_img((0, 0, 5, 5)).getpixel((2, 2)) == (0, 0, 255)


def test_pixel_font_prep_keeps_hard_edges():
    from winhands import vision
    img = Image.new("L", (2, 1))
    img.putpixel((1, 0), 255)
    big = vision.prep_ocr(img, 3, pixel=True)
    assert big.size == (6, 3) and set(big.tobytes()) == {0, 255}   # no blurred grey
    assert vision.fix_pixel_text("(—73.4 / –1.4)") == "(-73.4 / -1.4)"


def _fake_clock(monkeypatch):
    t, sleeps = [10.0], []

    def fake_sleep(s):
        sleeps.append(s)
        t[0] += s

    monkeypatch.setattr(vision.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(vision.time, "sleep", fake_sleep)
    return t, sleeps


def _frame(w=120, h=80, color=(0, 0, 0), patch=None):
    img = Image.new("RGB", (w, h), color)
    if patch is not None:
        x0, y0, x1, y1, col = patch
        img.paste(Image.new("RGB", (x1 - x0, y1 - y0), col), (x0, y0))
    return img


def test_capture_uses_screen_for_foreground_clipped_and_printwindow_when_covered(monkeypatch):
    def fake_u32(fg, iconic, rect):
        def get_rect(hwnd, rp):
            rp._obj.left, rp._obj.top, rp._obj.right, rp._obj.bottom = rect
            return 1
        return SimpleNamespace(GetForegroundWindow=lambda: fg, IsIconic=lambda h: iconic, GetWindowRect=get_rect)

    monkeypatch.setattr(vision, "desktop", lambda: (0, 0, 1920, 1080))
    screen_calls, pw_calls = [], []
    monkeypatch.setattr(vision, "_screen",
                        lambda box: (screen_calls.append(box), _frame(box[2] - box[0], box[3] - box[1]))[1])
    monkeypatch.setattr(vision, "grab_window",
                        lambda h: (pw_calls.append(h), (_frame(800, 600), (100, 100, 900, 700)))[1])

    # Maximized foreground window (-8..1928) -> fast screen grab clipped to virtual desktop
    monkeypatch.setattr(vision, "_u32", fake_u32(42, 0, (-8, -8, 1928, 1088)))
    img, box = vision.capture(hwnd=42)
    assert box == (0, 0, 1920, 1080) and img.size == (1920, 1080)
    assert screen_calls == [(0, 0, 1920, 1080)] and pw_calls == []

    # Foreground + explicit region -> screen grab of clipped region
    screen_calls.clear()
    img, box = vision.capture(region=(10, 20, 210, 120), hwnd=42)
    assert box == (10, 20, 210, 120) and screen_calls == [(10, 20, 210, 120)] and pw_calls == []

    # Covered window (not foreground) -> PrintWindow
    screen_calls.clear()
    monkeypatch.setattr(vision, "_u32", fake_u32(99, 0, (100, 100, 900, 700)))
    img, box = vision.capture(hwnd=42)
    assert box == (100, 100, 900, 700) and pw_calls == [42] and screen_calls == []

    # Minimized foreground window -> PrintWindow
    pw_calls.clear()
    monkeypatch.setattr(vision, "_u32", fake_u32(42, 1, (100, 100, 900, 700)))
    vision.capture(hwnd=42)
    assert pw_calls == [42] and screen_calls == []


def test_settle_stable_change_timeout_none_resize_and_zero(monkeypatch):
    _fake_clock(monkeypatch)
    monkeypatch.setattr(vision, "check", None)
    base_img, box = _frame(120, 80), (100, 200, 220, 280)

    # 1) Already stable and unchanged from base -> changed is None
    frames = iter([(_frame(120, 80), box), (_frame(120, 80), box), (_frame(120, 80), box)])
    monkeypatch.setattr(vision, "capture", lambda reg, hwnd: next(frames))
    img, b, ch = vision.settle(1, base=(base_img, box), timeout=1.0, interval=0.05, calm=2)
    assert b == box and ch is None and img.size == (120, 80)

    # 2) Changes then stabilizes -> changed bbox in screen coords
    f_changed = _frame(120, 80, patch=(16, 24, 48, 56, (255, 255, 255)))
    frames = iter([(_frame(120, 80), box), (f_changed, box), (f_changed, box), (f_changed, box)])
    img, b, ch = vision.settle(1, base=(base_img, box), timeout=1.0, interval=0.05, calm=2)
    assert ch == (116, 224, 148, 256)

    # 3) Never stabilizes -> timeout, returns last frame and diff from base
    alt = [(_frame(120, 80), box), (f_changed, box)] * 10
    frames = iter(alt)
    img, b, ch = vision.settle(1, base=(base_img, box), timeout=0.12, interval=0.05, calm=2)
    assert b == box

    # 4) base=None -> changed is full screen box
    frames = iter([(_frame(120, 80), box)] * 3)
    _, _, ch = vision.settle(1, base=None, timeout=1.0, interval=0.05, calm=2)
    assert ch == box

    # 5) Size changes between frames -> resets calm, treats resize from base as full box
    big_box = (100, 200, 260, 320)
    frames = iter([(_frame(120, 80), box), (_frame(160, 120), big_box),
                   (_frame(160, 120), big_box), (_frame(160, 120), big_box)])
    img, b, ch = vision.settle(1, base=(base_img, box), timeout=1.0, interval=0.05, calm=2)
    assert img.size == (160, 120) and b == big_box and ch == big_box

    # 6) timeout=0 -> one capture, no sleeping
    _, sleeps = _fake_clock(monkeypatch)
    monkeypatch.setattr(vision, "capture", lambda reg, hwnd: (_frame(120, 80), box))
    img, b, ch = vision.settle(1, base=(base_img, box), timeout=0)
    assert sleeps == [] and ch is None

    # 7) check() and normal policy enforced
    monkeypatch.setattr(vision, "check", lambda: (_ for _ in ()).throw(RuntimeError("killed")))
    with pytest.raises(RuntimeError, match="killed"):
        vision.settle(1)
    input_policy._enter_background()
    try:
        with pytest.raises(input_policy.BackgroundBlockedError):
            vision.settle(1)
    finally:
        input_policy._enter_normal()


def test_wait_text_appears_gone_timeout_and_check(monkeypatch):
    _fake_clock(monkeypatch)
    monkeypatch.setattr(vision, "check", None)

    # Appears after polling
    seq = iter([None, None, (320, 440)])
    seen_args = []
    def fake_find(text, region=None, scale=None, hwnd=None, pixel=False):
        seen_args.append((text, region, hwnd, pixel))
        return next(seq)
    monkeypatch.setattr(vision, "find_text", fake_find)
    got = vision.wait_text("Play", region=(0, 0, 500, 500), timeout=2.0, hwnd=77, interval=0.1, pixel=True)
    assert got == (320, 440) and seen_args[-1] == ("Play", (0, 0, 500, 500), 77, True)

    # gone=True
    seq = iter([(10, 20), (10, 20), None])
    monkeypatch.setattr(vision, "find_text", lambda *a, **kw: next(seq))
    assert vision.wait_text("Loading", timeout=2.0, gone=True, interval=0.1) is True

    # Timeout
    monkeypatch.setattr(vision, "find_text", lambda *a, **kw: None)
    with pytest.raises(TimeoutError, match="Missing"):
        vision.wait_text("Missing", timeout=0.25, interval=0.1)

    # check()
    monkeypatch.setattr(vision, "check", lambda: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        vision.wait_text("Anything", timeout=1.0)


def test_wait_stable_and_wait_change_with_hwnd(monkeypatch):
    _fake_clock(monkeypatch)
    monkeypatch.setattr(vision, "check", None)
    box = (50, 60, 170, 140)
    f0 = _frame(120, 80)
    f1 = _frame(120, 80, patch=(24, 16, 48, 40, (255, 0, 0)))

    # wait_change with hwnd uses capture() and maps bbox to screen coords
    seq = iter([(f0, box), (f0, box), (f1, box)])
    monkeypatch.setattr(vision, "capture", lambda reg, hwnd: next(seq))
    monkeypatch.setattr(vision, "grab", lambda *a: (_ for _ in ()).throw(AssertionError("grab used")))
    bb = vision.wait_change(timeout=1.0, interval=0.05, hwnd=55)
    assert bb == (74, 76, 98, 100)

    # wait_stable with hwnd uses capture(), resets on resize, succeeds on n calm frames
    seq = iter([(f0, box), (f1, box), (_frame(140, 90), (50, 60, 190, 150)),
                (_frame(140, 90), (50, 60, 190, 150)), (_frame(140, 90), (50, 60, 190, 150))])
    assert vision.wait_stable(timeout=1.0, interval=0.05, n=2, hwnd=55) is True

    # wait_stable timeout when frames keep changing
    alt = iter([(f0, box), (f1, box)] * 10)
    monkeypatch.setattr(vision, "capture", lambda reg, hwnd: next(alt))
    assert vision.wait_stable(timeout=0.12, interval=0.05, n=2, hwnd=55) is False

    # without hwnd -> keeps legacy grab(region) path
    arr0, arr1 = np.asarray(f0), np.asarray(f1)
    gseq = iter([arr0, arr0, arr1])
    monkeypatch.setattr(vision, "grab", lambda reg: next(gseq))
    assert vision.wait_change(region=(10, 20, 130, 100), timeout=1.0, interval=0.05) == (34, 36, 58, 60)
    gseq = iter([arr0, arr0, arr0])
    assert vision.wait_stable(region=(10, 20, 130, 100), timeout=1.0, interval=0.05, n=2) is True

    # check() respected
    monkeypatch.setattr(vision, "check", lambda: (_ for _ in ()).throw(RuntimeError("abort")))
    with pytest.raises(RuntimeError, match="abort"):
        vision.wait_change(hwnd=55)
    with pytest.raises(RuntimeError, match="abort"):
        vision.wait_stable(hwnd=55)

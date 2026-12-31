import ctypes, math, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import numpy as np
import pytest

from winhands import overlay

W, H = 400, 300
A, B = overlay.PALETTES["claude"]


def _arr(buf, w=W, h=H):
    return np.frombuffer(buf, np.uint8).reshape(h, w, 4)  # premultiplied B, G, R, A


def _px(buf, x, y, w=W):
    i = (y * w + x) * 4
    return tuple(buf[i:i + 4])


def _straight_rgb(px):
    b, g, r, a = px
    return tuple(c * 255 / a for c in (r, g, b))


def _close(c1, c2, tol=28):
    return all(abs(x - y) <= tol for x, y in zip(c1, c2))


def _run(mask):
    idx = np.flatnonzero(mask)
    return idx[0], idx[-1]


# --- edge strips & window glow ---

def test_frame_length_is_w_h_4():
    assert len(overlay.frame(W, H)) == W * H * 4
    assert len(overlay.frame(W, H, scale=2.0)) == W * H * 4


def test_edge_line_has_a_to_b_gradient_and_rounded_corners():
    buf = overlay.frame(W, H, radius=8)
    # Rounded corner at (0, 0) is cleanly clipped transparent; straight edge at mid-left is opaque luminous stroke
    assert _px(buf, 0, 0)[3] == 0
    assert _px(buf, 0, H // 2)[3] >= 0.85 * 255 and _px(buf, 1, H // 2)[3] >= 0.85 * 255
    assert _px(buf, 4, H // 2)[3] < 0.75 * 255
    # Square (maximized) corner at radius=0 is opaque at (0, 0) and (W-1, H-1)
    sq = overlay.frame(W, H, radius=0)
    assert _px(sq, 0, 0)[3] >= 0.85 * 255
    assert _px(sq, W - 1, H - 1)[3] >= 0.85 * 255
    # Top-left near A (warm bright orange), bottom-right near B (deep coral)
    r_tl, g_tl, b_tl = _straight_rgb(_px(sq, 1, 1))
    r_br, g_br, b_br = _straight_rgb(_px(sq, W - 2, H - 2))
    assert r_tl > g_tl > b_tl and r_br > g_br >= b_br - 5
    assert g_tl > g_br  # brighter amber-orange at top-left -> deeper coral at bottom-right


def test_line_scales_with_dpi():
    buf = overlay.frame(2 * W, 2 * H, scale=2.0, radius=0)
    px = lambda x, y: _px(buf, x, y, 2 * W)
    assert px(4, H)[3] >= 0.85 * 255 and px(7, H)[3] < 0.75 * 255


def test_glow_decays_monotonically_and_tapers_to_zero_at_glow_reach():
    buf = overlay.frame(W, H, radius=0)
    alphas = [_px(buf, x, H // 2)[3] for x in range(3, overlay.GLOW)]
    assert alphas == sorted(alphas, reverse=True)
    assert alphas[0] > alphas[len(alphas) // 2] > 0
    assert all(_px(buf, x, H // 2) == (0, 0, 0, 0) for x in (overlay.GLOW, overlay.GLOW + 8, W // 2))


def test_edge_strips_cover_perimeter_only_and_leave_interior_hollow():
    strips = overlay.edge_strips(1920, 1080, scale=1.0, palette=A and (A, B), radius=8)
    assert set(strips) == {"top", "bottom", "left", "right"}
    total_bytes = sum(len(s[4]) for s in strips.values())
    assert total_bytes < 900_000  # < 0.9 MB total vs 15.8 MB for full-screen bitmaps
    # Non-overlapping exact coverage of the 26px perimeter
    _, _, tw, th, _ = strips["top"]
    _, by, bw, bh, _ = strips["bottom"]
    _, ly, lw, lh, _ = strips["left"]
    rx, ry, rw, rh, _ = strips["right"]
    assert (tw, th) == (1920, overlay.GLOW)
    assert (by, bw, bh) == (1080 - overlay.GLOW, 1920, overlay.GLOW)
    assert (ly, lw, lh) == (overlay.GLOW, overlay.GLOW, 1080 - 2 * overlay.GLOW)
    assert (rx, ry, rw, rh) == (1920 - overlay.GLOW, overlay.GLOW, overlay.GLOW, 1080 - 2 * overlay.GLOW)


@pytest.mark.parametrize("state,k", [("acting", 1.0), ("thinking", 0.66), ("paused", 0.38)])
def test_state_scales_the_glow(state, k):
    acting_a = _px(overlay.frame(W, H, state="acting", radius=0), 8, H // 2)[3]
    state_a = _px(overlay.frame(W, H, state=state, radius=0), 8, H // 2)[3]
    assert abs(state_a - round(acting_a * k)) <= 3


def test_stopped_has_no_glow():
    assert set(overlay.frame(W, H, state="stopped")) == {0}


def test_frame_is_premultiplied_in_every_state():
    for state in overlay.STATES:
        a = _arr(overlay.frame(W, H, text=overlay.STATUS[state], state=state))
        assert (a[..., :3].max(-1) <= a[..., 3]).all()


# --- floating status pill ---

def _pill_rows(buf, w, h, scale=1.0):
    skip = round(6 * scale)
    col = _arr(buf, w, h)[:, w // 2, 3]
    first, last = _run(col[skip:h // 2] >= 220)
    return first + skip, last + skip


def _pill_cols(buf, w, h, y):
    return _run(_arr(buf, w, h)[y, :, 3] >= 220)


def test_banner_is_sleek_30px_tall_centred_at_top():
    w, h = 800, 300
    buf = overlay.frame(w, h, text="is working")
    top, bottom = _pill_rows(buf, w, h)
    assert abs(top - 10) <= 2 and abs((bottom - top + 1) - overlay.PILL_H) <= 2
    left, right = _pill_cols(buf, w, h, top + overlay.PILL_H // 2)
    assert abs((left + right) / 2 - w / 2) <= 2


def test_banner_scales_with_dpi():
    w, h = 1600, 600
    top, bottom = _pill_rows(overlay.frame(w, h, scale=2.0, text="is working"), w, h, scale=2.0)
    assert abs(top - 20) <= 3 and abs((bottom - top + 1) - overlay.PILL_H * 2) <= 3


def test_no_text_means_no_banner():
    assert _arr(overlay.frame(800, H), 800, H)[10:42, 400, 3].max() < 220


def _pill_width(state, w=1000, h=200):
    buf = overlay.frame(w, h, text="is paused", state=state)
    left, right = _pill_cols(buf, w, h, 24)
    return right - left + 1


def test_shortcut_group_is_present_unless_stopped_or_narrow():
    stopped = _pill_width("stopped")
    for state in ("acting", "thinking", "paused"):
        assert _pill_width(state) - stopped >= 50
    narrow_img, nm = overlay._banner(1.0, "is working", "acting", overlay.PALETTES["claude"], compact=True)
    full_img, fm = overlay._banner(1.0, "is working", "acting", overlay.PALETTES["claude"], compact=False)
    assert (full_img.width - 2 * fm) - (narrow_img.width - 2 * nm) >= 50


def test_pill_grows_with_the_status_text():
    buf = overlay.frame(1000, 200, text="is working on a much longer status message", state="stopped")
    left, right = _pill_cols(buf, 1000, 200, 24)
    assert right - left + 1 > _pill_width("stopped") + 100


def test_status_texts_cover_every_state():
    assert set(overlay.STATUS) == set(overlay.STATES) == {"acting", "thinking", "paused", "stopped"}
    assert overlay.STATUS["acting"] == "is working"


# --- palettes / providers / border toggle ---

def test_palette_stops_have_distinct_provider_hues():
    for key in ("claude", "antigravity", "codex"):
        a, b = overlay.PALETTES[key]
        assert len(a) == 3 and len(b) == 3
    # Claude: warm orange (R > G > B); Antigravity: sky-to-cobalt blue (B > R)
    assert overlay.PALETTES["claude"][0][0] > overlay.PALETTES["claude"][0][1] > overlay.PALETTES["claude"][0][2]
    assert overlay.PALETTES["antigravity"][0][2] > overlay.PALETTES["antigravity"][0][0]


def test_frame_palette_blue_and_gray():
    b, g, r, a = _px(overlay.frame(W, H, palette=overlay.PALETTES["antigravity"], radius=0), 1, H // 2)
    assert a >= 0.85 * 255 and b > r
    b, g, r, a = _px(overlay.frame(W, H, palette=overlay.PALETTES["codex"], radius=0), 1, H // 2)
    assert a >= 0.85 * 255 and max(b, g, r) - min(b, g, r) <= 18


def test_border_enabled_defaults_on_and_respects_env(monkeypatch):
    monkeypatch.delenv("WINHANDS_BORDER", raising=False)
    monkeypatch.delenv("WINHANDS_TAKEOVER_BORDER", raising=False)
    assert overlay.border_enabled() is True
    monkeypatch.setenv("WINHANDS_BORDER", "0")
    assert overlay.border_enabled() is False
    monkeypatch.delenv("WINHANDS_BORDER")
    monkeypatch.setenv("WINHANDS_TAKEOVER_BORDER", "0")
    assert overlay.border_enabled() is False


def test_monitor_defaults_to_primary():
    u = ctypes.windll.user32
    primary = (0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1))
    assert overlay.monitor(0)[0] == primary
    assert overlay.monitor(0xDEAD)[0] == primary


def test_provider_for_maps_client_names(monkeypatch):
    monkeypatch.delenv("WINHANDS_PROVIDER", raising=False)
    assert overlay.provider_for("claude-code") == "claude"
    assert overlay.provider_for("Antigravity") == "antigravity"
    assert overlay.provider_for("agy-cli") == "antigravity"
    assert overlay.provider_for("codex-mcp-client") == "codex"
    assert overlay.provider_for("openai-chatgpt") == "codex"
    assert overlay.provider_for(None) == "claude" and overlay.provider_for("whatever") == "claude"


def test_provider_env_override(monkeypatch):
    monkeypatch.setenv("WINHANDS_PROVIDER", "codex")
    assert overlay.provider_for("claude-code") == "codex"


# --- cursor ---

def _cpx(res, x, y):
    w, h, buf, _ = res
    return tuple(buf[(y * w + x) * 4:(y * w + x) * 4 + 4])


def test_cursor_bitmap_is_64px_with_hotspot_at_32_26():
    w, h, buf, hot = overlay.cursor_frame()
    assert (w, h, hot, len(buf)) == (64, 64, (32, 26), 64 * 64 * 4)
    w, h, buf, hot = overlay.cursor_frame(scale=2.0)
    assert (w, h, hot, len(buf)) == (128, 128, (64, 52), 128 * 128 * 4)


def test_cursor_arrow_is_opaque_near_the_tip_and_corners_are_clear():
    res = overlay.cursor_frame()
    assert _cpx(res, 36, 33)[3] == 255
    assert _cpx(res, 0, 0) == (0, 0, 0, 0)
    assert _cpx(res, 63, 63) == (0, 0, 0, 0)


def test_cursor_halo_fades_out_from_the_hotspot():
    res = overlay.cursor_frame()
    near, far = _cpx(res, 20, 26)[3], _cpx(res, 14, 26)[3]
    assert 0 < far < near < 80
    assert _cpx(res, 8, 26)[3] == 0


def test_cursor_fill_follows_the_palette():
    b, g, r, a = _cpx(overlay.cursor_frame(), 36, 33)
    assert r > g > b
    b, g, r, a = _cpx(overlay.cursor_frame(palette=overlay.PALETTES["antigravity"]), 36, 33)
    assert b > r


def test_cursor_moving_draws_a_trail_behind_the_motion():
    idle, moving = overlay.cursor_frame(), overlay.cursor_frame(motion=(1, 0))
    assert _cpx(moving, 17, 26)[3] > _cpx(idle, 17, 26)[3] + 20
    assert _cpx(moving, 47, 24)[3] <= _cpx(idle, 47, 24)[3] + 5


def test_cursor_click_draws_a_ripple_ring():
    idle, click = overlay.cursor_frame(), overlay.cursor_frame(click=0.05)
    ring = max(_cpx(click, x, 26)[3] for x in range(44, 53))
    assert ring >= 100 and ring > max(_cpx(idle, x, 26)[3] for x in range(44, 53)) + 60


def test_cursor_click_ripple_is_over_after_25_percent_of_the_cycle():
    assert overlay.cursor_frame(click=0.5) == overlay.cursor_frame()


def test_cursor_click_presses_the_arrow_to_90_percent_at_54ms():
    tip = lambda **kw: _cpx(overlay.cursor_frame(**kw), 46, 34)[3]
    assert tip() == 255 and tip(click=0.03) < 255


def test_cursor_is_premultiplied():
    for kw in ({}, {"motion": (1, 1)}, {"click": 0.3}):
        w, h, buf, _ = overlay.cursor_frame(**kw)
        a = _arr(buf, w, h)
        assert (a[..., :3].max(-1) <= a[..., 3]).all()


def test_monitor_accepts_a_screen_point():
    from winhands.overlay import monitor
    assert monitor((0, 0)) == monitor(0)


class _Desktop:
    """The Z-order of Windows, top to bottom. A window put at HWND_TOP by a process that is not in front goes under the
    window in front (seen live: the border was drawn, under the window that the user was looking at)."""
    def __init__(self, order, topmost, front):
        self.z, self.top, self.front, self.moves = list(order), set(topmost), front, []

    def IsWindow(self, h): return h in self.z
    def IsWindowVisible(self, h): return 1
    def GetWindowLongW(self, h, i): return overlay.WS_EX_TOPMOST if h in self.top else 0

    def GetWindow(self, h, cmd):
        i = self.z.index(h)
        return self.z[i - 1] if i else 0

    def SetWindowPos(self, h, after, x, y, w, hp, flags):
        assert h not in (self.front, 10) and flags & overlay.SWP_NOACTIVATE   # only our own windows, never the focus
        self.moves.append((h, after))
        self.z.remove(h)
        if after in (-1, -2):
            (self.top.add if after == -1 else self.top.discard)(h)
        if after > 0:
            i = self.z.index(after) + 1
        elif after == -1 or h in self.top:
            i = 0
        elif after == 0 and self.front in self.z and self.front not in self.top:
            i = self.z.index(self.front) + 1
        else:
            i = next((k for k, x in enumerate(self.z) if x not in self.top), len(self.z))
        self.z.insert(i, h)
        return 1


@pytest.mark.parametrize("order, topmost, front, want", [
    ([77, 10, 200, 201], {77}, 10, [77, 201, 200, 10]),          # the user looks at it; the taskbar is always on top
    ([10, 200, 201], (), 10, [201, 200, 10]),
    ([77, 55, 10, 200, 201], {77}, 55, [77, 55, 201, 200, 10]),  # beside another window that has the focus
    ([77, 10, 200, 201], {77, 10}, 10, [77, 201, 200, 10]),      # a window that is always on top itself
    ([77, 10, 200, 201], {77}, 77, [77, 201, 200, 10]),          # in front of it, another that is always on top
])
def test_the_border_is_right_above_its_window_wherever_that_is(monkeypatch, order, topmost, front, want):
    desk = _Desktop(order, topmost, front)
    monkeypatch.setattr(overlay, "_u", desk)
    overlay._stack_above_target([200, 201], 10, {200, 201})
    assert desk.z == want
    assert bool({200, 201} & desk.top) == (10 in desk.top)       # never left over everything else
    desk.moves.clear()
    overlay._stack_above_target([200, 201], 10, {200, 201})
    assert desk.moves == []                                      # and it rests there: moving it again would flicker

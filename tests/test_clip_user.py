"""What the user copies while winhands copies or pastes is never lost."""
import contextlib
from types import SimpleNamespace

import pytest

import winhands
from winhands import uia

FOREIGN, BY_USER = winhands.clipboard._clip_foreign, winhands.clipboard._clip_by_user


class _Clip:
    """Clipboard with an owner: `data` is a text, bytes for an image, or None when empty."""

    def __init__(self, data):
        self.data, self.owner = data, 0


@pytest.fixture
def clip(monkeypatch):
    c = _Clip("de antes")
    pids = {9: 1, 77: 2, 0: 0}                     # 9: the browser winhands works in; 77: the program the user is in
    text = lambda: c.data if isinstance(c.data, str) else None

    def put(t):
        c.data, c.owner = t, 0
    monkeypatch.setattr(winhands.clipboard, "_clip_foreign", FOREIGN)
    monkeypatch.setattr(winhands.clipboard, "_clip_by_user", BY_USER)
    monkeypatch.setattr(winhands.clipboard, "_PASTE_OFFER", None)
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(
        GetClipboardOwner=lambda: c.owner, CountClipboardFormats=lambda: c.data is not None,
        IsClipboardFormatAvailable=lambda f: isinstance(c.data, str)))
    monkeypatch.setattr(winhands.clipboard, "_clip_get", text)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: ("snap", c.data))
    monkeypatch.setattr(winhands.clipboard, "_clip_restore", lambda s: put(s[1]))
    monkeypatch.setattr(winhands.clipboard, "_clip_set_transient", put)
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda *a, **k: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_lock", lambda **k: contextlib.nullcontext())
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: pids[h])
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 77))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    monkeypatch.setattr(uia.inputs, "virtual", True)
    return c


def _desk():
    d = object.__new__(uia.Desk)
    d.stop = d._target_there = lambda: None
    d.lock_window = d._reset_wake = lambda h: None
    d.resolve = lambda t=None: SimpleNamespace(NativeWindowHandle=9)
    return d


@pytest.mark.parametrize("theirs", ["algo mío", b"una captura"])
def test_paste_keeps_what_the_user_copied_meanwhile(clip, monkeypatch, theirs):
    def key(k, **kw):
        clip.data, clip.owner = theirs, 77
    monkeypatch.setattr(uia.inputs, "vkey", key)
    _desk().paste("formula", hwnd=9)
    assert clip.data == theirs


def test_paste_gives_back_the_old_clipboard_when_nobody_touched_it(clip, monkeypatch):
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: None)
    _desk().paste("formula", hwnd=9)
    assert clip.data == "de antes"


def test_copy_does_not_take_the_users_copy_for_the_text_of_the_page_nor_lose_it(clip, monkeypatch):
    pressed = []

    def key(k, **kw):
        if k == "ctrl+c":
            pressed.append(k)
            clip.data, clip.owner = ("algo mío", 77) if len(pressed) == 1 else ("texto de la página", 9)
    monkeypatch.setattr(uia.inputs, "vkey", key)
    assert _desk().copy() == "texto de la página"
    assert len(pressed) == 2 and clip.data == "algo mío"


def test_copy_keeps_what_the_user_copied_after_the_page_answered(clip, monkeypatch):
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: k == "ctrl+c" and clip.__dict__.update(data="página", owner=9))
    real = winhands.clipboard._clip_get
    seen = []

    def get():
        t = real()
        if t == "página" and not seen:
            seen.append(1)
            clip.data, clip.owner = "algo mío", 77
            return t
        return t
    monkeypatch.setattr(winhands.clipboard, "_clip_get", get)
    monkeypatch.setattr(winhands.clipboard, "_clip_by_user", lambda h: False)
    assert _desk().copy() == "página" and clip.data == "algo mío"


def test_our_own_offer_is_never_the_users(clip, monkeypatch):
    monkeypatch.setattr(winhands.clipboard, "_PASTE_OFFER", SimpleNamespace(hwnd=5))
    clip.data, clip.owner = "lo que sea", 5
    assert winhands.clipboard._clip_foreign(set()) is False


def test_a_late_answer_of_the_page_is_not_a_copy_of_the_user(clip, monkeypatch):
    late = []

    def give_back(prev, ours, h=0, real=winhands.clipboard._clip_give_back):
        clip.data, clip.owner = "texto de la página", 9      # after copy() stopped waiting
        late.append(1)
        real(prev, ours, h)
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: None)
    monkeypatch.setattr(winhands.clipboard, "_clip_give_back", give_back)
    _desk().copy()
    assert late and clip.data == "de antes"


@pytest.mark.parametrize("late, kept", [("texto de la página", "de antes"), ("algo mío", "algo mío"),
                                        (b"una captura", b"una captura")])
def test_a_text_from_the_users_own_browser_is_told_by_what_the_page_answers(clip, monkeypatch, late, kept):
    """The user is in another window of the same browser: its copies and the page's have the same owner."""
    pressed = []

    def key(k, **kw):
        if k == "ctrl+c":
            pressed.append(k)
            if len(pressed) == 2:
                clip.data, clip.owner = "texto de la página", 9

    def keep(*a, _real=winhands.clipboard._clip_keep):
        if len(pressed) == 1:
            clip.data, clip.owner = late, 9                  # between the first try and the second
        return _real(*a)
    monkeypatch.setattr(winhands.clipboard, "_clip_keep", keep)
    monkeypatch.setattr(uia.inputs, "vkey", key)
    d = _desk()
    rec = {"hwnd": 9, "role": "edit", "name": "Nota", "value": "", "rect": (0, 0, 9, 9)}
    d._id, d._checked = lambda *a: 1, lambda i: (rec, {"rect": rec["rect"]})
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=True, NativeWindowHandle=0)
    d._read_value = lambda r: "texto de la página"
    d._require_focus = lambda *a: None
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 9, GetWindowRect=lambda *a: 0))
    assert d.copy(id=1) == "texto de la página"
    assert len(pressed) == 2 and clip.data == kept


@pytest.mark.parametrize("late, kept", [("el campo", "de antes"), ("algo mío", "algo mío")])
def test_when_the_page_never_answers_what_the_field_shows_tells_whose_text_it_was(clip, monkeypatch, late, kept):
    pressed = []

    def keep(*a, _real=winhands.clipboard._clip_keep):
        if len(pressed) == 1:
            clip.data, clip.owner = late, 9
        return _real(*a)
    monkeypatch.setattr(winhands.clipboard, "_clip_keep", keep)
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: k == "ctrl+c" and pressed.append(k))
    monkeypatch.setattr(uia.inputs, "user_idle", lambda: 0.2)
    monkeypatch.setattr(winhands.winapi, "_u32", SimpleNamespace(GetForegroundWindow=lambda: 9, GetWindowRect=lambda *a: 0))
    d = _desk()
    rec = {"hwnd": 9, "role": "edit", "name": "Nota", "value": "el campo", "rect": (0, 0, 9, 9)}
    d._id, d._checked = lambda *a: 1, lambda i: (rec, {"rect": rec["rect"]})
    d._ctl = lambda r: SimpleNamespace(HasKeyboardFocus=True, NativeWindowHandle=0)
    d._read_value = lambda r: "el campo"
    d._require_focus = lambda *a: None
    assert d.copy(id=1) == "el campo" and clip.data == kept


def test_the_text_stays_on_the_clipboard_until_a_second_ctrl_v_has_passed_too(monkeypatch):
    """Seen in Chrome: a busy page reads the text for the first Ctrl+V, only late, and the second one found what the user
    had copied, or nothing, in a field that had been emptied for it."""
    did, now = [], [100.0]
    monkeypatch.setattr(uia.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(uia.time, "sleep", lambda s: did.append(("sleep", s)))
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vkey", lambda spec, **kw: did.append(spec))
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Chrome_WidgetWin_1")
    monkeypatch.setattr(winhands.winapi, "_pid", lambda h: 42)
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: "prev")
    monkeypatch.setattr(winhands.clipboard, "_clip_give_back", lambda *a: did.append("give back"))
    reads = iter([False, True])

    class Offer:
        def __init__(self):
            self.read = next(reads)

        def wait(self, timeout):
            now[0] += timeout
            return self.read
    monkeypatch.setattr(winhands.clipboard, "_clip_offer", lambda text, target_pid=0: Offer())
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = lambda h: None
    d._reset_wake = lambda h=None: None
    d._clear_field = lambda *a: did.append("clear")
    d.paste("formula()", hwnd=9, replace=True)
    assert [x for x in did if isinstance(x, str)] == ["clear", "ctrl+v", "clear", "ctrl+v", "give back"]
    last = len(did) - 1 - did[::-1].index("ctrl+v")
    assert sum(x[1] for x in did[last:] if isinstance(x, tuple)) >= 1


def test_paste_into_a_classic_edit_does_not_use_the_clipboard(monkeypatch):
    """Its Ctrl+V can be taken late, when the user's clipboard is back: it pasted what the user had copied."""
    got = []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Notepad")
    monkeypatch.setattr(uia.inputs, "plain_edit_at", lambda h: 77)
    monkeypatch.setattr(uia.inputs, "edit_insert", lambda *a: got.append(a))
    monkeypatch.setattr(winhands.clipboard, "_clip_save", lambda: pytest.fail("the clipboard was used"))
    d = object.__new__(uia.Desk)
    d.stop = lambda: None
    d.lock_window = lambda h: None
    d._reset_wake = lambda h=None: None
    d.paste("a\nb", hwnd=9, replace=True)
    assert got == [(77, "a\nb", True)]


def test_paste_passes_point_only_when_it_just_clicked_the_field(monkeypatch):
    calls, got = [], []
    monkeypatch.setattr(uia.inputs, "virtual", True)
    monkeypatch.setattr(uia.inputs, "vclick_at", lambda x, y, hwnd=None: None)
    monkeypatch.setattr(uia.inputs, "_child_target", lambda h, x=None, y=None: 77)
    monkeypatch.setattr(winhands.winapi, "_class_name", lambda h: "Notepad")
    monkeypatch.setattr(uia.inputs, "plain_edit_at", lambda *a: calls.append(a) or 77)
    monkeypatch.setattr(uia.inputs, "_drain", lambda *a: True)
    monkeypatch.setattr(uia.inputs, "edit_insert", lambda *a: got.append(a))
    monkeypatch.setattr(uia.time, "sleep", lambda s: None)
    d = _desk()
    rec = {"hwnd": 9, "role": "edit", "name": "Note", "rect": (40, 50, 60, 70)}
    d._id, d._checked = lambda *a: 1, lambda i: (rec, {"rect": rec["rect"]})
    d.paste("no target", hwnd=9)
    d.paste("with target", id=1)
    assert calls == [(9,), (9, (50, 60))] and got == [(77, "no target", False), (77, "with target", False)]


def test_clip_restore_retries_until_clipboard_opens(monkeypatch):
    opens, written = iter([False, False, True]), []
    now = [0.0]
    monkeypatch.setattr(winhands.clipboard, "_open_clip", lambda: next(opens))
    monkeypatch.setattr(winhands.clipboard, "_clip_put_bytes", lambda fmt, raw: written.append((fmt, raw)) or True)
    monkeypatch.setattr(winhands.winapi, "_mu", SimpleNamespace(EmptyClipboard=lambda: None, CloseClipboard=lambda: None))
    monkeypatch.setattr(winhands.clipboard.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(winhands.clipboard.time, "monotonic", lambda: now[0])
    winhands.clipboard._clip_restore([(13, b"h\x00i\x00\x00\x00")])
    assert written == [(13, b"h\x00i\x00\x00\x00")]

    monkeypatch.setattr(winhands.clipboard, "_open_clip", lambda: False)
    with pytest.raises(OSError, match="restore"):
        winhands.clipboard._clip_restore([(13, b"h\x00i\x00\x00\x00")], wait=0.05)


def test_paste_retries_give_back_on_transient_error(clip, monkeypatch):
    tries = []

    def give_back(prev, ours, h=0):
        tries.append(1)
        if len(tries) == 1:
            raise OSError("busy")
        clip.data = prev[1]
    monkeypatch.setattr(winhands.clipboard, "_clip_give_back", give_back)
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: None)
    _desk().paste("formula", hwnd=9)
    assert len(tries) == 2 and clip.data == "de antes"


def test_holds_all_restores_user_clipboard_even_when_first_copy_answers_late(clip, monkeypatch):
    """Chrome answers a timed-out Ctrl+C with CRLF after copy() #1 returned; copy() #2 then sees it as prev."""
    calls, seen_flags = [], []
    monkeypatch.setattr(uia.inputs, "vkey", lambda k, **kw: None)
    d = _desk()

    def copy(hwnd=None, _wait=0, _reply_wait=0.55, _own_clip=True, _ours=None):
        calls.append(_wait)
        seen_flags.append(_own_clip)
        if len(calls) == 1:
            clip.data, clip.owner = "a\r\nb", 9  # late answer from first Ctrl+C
            if _ours is not None:
                _ours.add("a")  # partial reply also recorded in shared ours
            return None
        return clip.data
    d.copy = copy
    assert d._holds_all(9, "a\r\nb") is True
    assert seen_flags == [False, False] and clip.data == "de antes"
    # Verify CRLF input also recognizes LF late reply as ours
    calls.clear()
    def copy_lf(hwnd=None, _wait=0, _reply_wait=0.55, _own_clip=True, _ours=None):
        calls.append(_wait)
        if len(calls) == 1:
            clip.data, clip.owner = "a\nb", 9
            return None
        return clip.data
    d.copy = copy_lf
    assert d._holds_all(9, "a\r\nb") is True
    assert clip.data == "de antes"

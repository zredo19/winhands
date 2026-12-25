"""An action whose window was closed must not land in the window the user has in front."""
from types import SimpleNamespace

import pytest

from winhands import inputs, uia

GONE, USER, OWNER = 5, 77, 6


@pytest.fixture
def desk(monkeypatch):
    """The target GONE was closed; the user has USER in front. sent: where each key or text went."""
    d, sent = uia.Desk.__new__(uia.Desk), []
    win = lambda h: SimpleNamespace(NativeWindowHandle=h)
    d.__dict__.update(_win=win(GONE), _win_hwnd=GONE, ghosts={})
    d.stop, d._chat_guard, d.lock_window = (lambda: None), (lambda *a, **k: None), (lambda h: None)
    d.resolve = lambda *a: win(USER)
    d._reset_wake = d._browser_key = lambda *a: sent.append(a) and False
    u = SimpleNamespace(IsWindow=lambda h: h in (USER, OWNER), GetForegroundWindow=lambda: USER)
    monkeypatch.setattr(uia, "_u32", u)
    monkeypatch.setattr(inputs, "_u32", u)
    monkeypatch.setattr(inputs, "virtual", True)
    monkeypatch.setattr(inputs, "vkey", lambda *a, **k: sent.append(k))
    monkeypatch.setattr(inputs, "vtext", lambda *a, **k: sent.append(k))
    monkeypatch.setattr(uia, "_class_name", lambda h: "Notepad")
    return d, sent


@pytest.mark.parametrize("act", [lambda d: d.key("ctrl+w"), lambda d: d.type("abc"), lambda d: d.paste("abc"),
                                 lambda d: d.copy(), lambda d: d.open_url("https://a.example/")])
def test_nothing_is_sent_when_the_target_was_closed(desk, act):
    d, sent = desk
    with pytest.raises(inputs.TargetClosed, match="observe"):
        act(d)
    assert sent == []


def test_a_closed_dialog_still_goes_on_in_its_owner(desk):
    d, sent = desk
    d._dialog_owners = {GONE: OWNER}
    d.key("enter")
    assert sent[-1] == {"times": 1, "hwnd": USER}  # what resolve() answers: it knows the owner


def test_without_a_target_yet_the_window_in_front_is_used_as_before(desk):
    d, sent = desk
    d.__dict__.update(_win=None, _win_hwnd=0)
    d.key("enter")
    d.type("abc")
    assert [x["hwnd"] for x in sent if isinstance(x, dict)] == [USER, USER]


def test_raw_keys_do_not_fall_back_to_the_front_window(desk, monkeypatch):
    d, _ = desk
    monkeypatch.setattr(inputs, "target_hwnd", lambda: 0)
    monkeypatch.setattr(inputs, "target_closed", d.target_closed, raising=False)
    with pytest.raises(inputs.TargetClosed):
        inputs._resolve_hwnd_at()
    assert inputs._resolve_hwnd_at(hwnd=USER) == USER      # a window named by the agent
    d.__dict__.update(_win=None, _win_hwnd=0)
    assert inputs._resolve_hwnd_at() == USER               # no target yet: as before

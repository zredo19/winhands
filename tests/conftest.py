"""Shared test safety: unit tests must not touch the real clipboard."""
import os

import pytest

REAL_CLIPBOARD = ("paste_offer", "clip_save_restore")  # these save the clipboard and put it back


@pytest.fixture(autouse=True)
def _no_real_clipboard(request, monkeypatch):
    from winhands import uia
    if any(k in request.node.name for k in REAL_CLIPBOARD):
        return
    # a turn of their own: waiting for, or holding, the real one gets in the way of the sessions at work
    monkeypatch.setattr(uia.clipboard, "_CLIP_MUTEX_NAME", f"Local\\winhands-clipboard-test-{os.getpid()}")

    def refuse(*a, **kw):
        pytest.fail("this test reached the real clipboard: fake it")
    for name in ("_open_clip", "_PasteOffer"):
        monkeypatch.setattr(uia.clipboard, name, refuse)
    # what a test's clipboard holds at the end was put there by winhands, unless the test says otherwise
    monkeypatch.setattr(uia.clipboard, "_clip_foreign", lambda ours, h=0: False)
    monkeypatch.setattr(uia.clipboard, "_clip_by_user", lambda h: False)

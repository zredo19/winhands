import pytest


@pytest.fixture(autouse=True)
def _restore_input_policy(monkeypatch):
    """server.main() now locks the process into background mode by default: never leak that lock or mode."""
    from winhands import input_policy
    monkeypatch.delenv("WINHANDS_BACKGROUND", raising=False)
    monkeypatch.delenv("WINHANDS_FOREGROUND", raising=False)
    mode, locked = input_policy._mode, input_policy._background_only
    yield
    input_policy._mode, input_policy._background_only = mode, locked


@pytest.fixture(autouse=True)
def _fake_hwnds_are_live_windows(monkeypatch):
    """Tests drive fake target handles ('123'): never prune them as closed windows."""
    from winhands import background_mode
    monkeypatch.setattr(background_mode, '_window_exists', lambda hwnd: True)


@pytest.fixture(autouse=True)
def _fresh_posted_route_memory():
    """background_mode remembers processes whose native DLL refused input (posted route) for the server's life:
    never let one test's fake refusal reroute the next test."""
    from winhands import background_mode
    background_mode._state['posted_pids'].clear()
    background_mode._state.pop('fallbacks', None)
    yield
    background_mode._state['posted_pids'].clear()

"""Internal quarantine; coordinated transitions and pinned routing are not enabled."""
_mode = 'normal'
_background_only = False


class BackgroundBlockedError(RuntimeError):
    """A legacy desktop helper has no authorized background route."""


def is_normal():
    return _mode == 'normal'


def is_background_only():
    return _background_only


def lock_background_only():
    global _background_only, _mode
    _background_only = True
    _mode = 'background'


def _unlock_for_tests():
    global _background_only
    _background_only = False


def _enter_background():
    global _mode
    _mode = 'background'


def _disarm():
    global _mode
    _mode = 'disarmed'


def _enter_normal():
    global _mode
    _mode = 'background' if _background_only else 'normal'


def require_normal(operation):
    if not is_normal():
        raise BackgroundBlockedError(f'{operation} blocked while input policy is {_mode}; no authorized background route')

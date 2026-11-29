"""winhands: computer use MCP server for Windows."""
import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
globals().pop("__version__", None)  # keep importlib.reload() working with lazy __version__


def __getattr__(name):
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version
        try:
            v = version("winhands")
        except PackageNotFoundError:  # running from a source tree that is not installed
            v = "unknown"
        globals()["__version__"] = v
        return v
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

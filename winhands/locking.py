"""One session at a time per window: locks between the winhands processes of this PC."""
import atexit, json, os, pathlib, threading, time, weakref

from . import common, winapi
from .tree import _clip


# ---------- cross-process multi-agent window coordination ----------

LOCK_TIMEOUT = float(os.environ.get("WINHANDS_LOCK_TIMEOUT", "15"))
CLAIM_TTL = float(os.environ.get("WINHANDS_CLAIM_TTL", "35"))


def _cleanup_locks(ref):
    wl = ref()
    if wl is not None:
        try:
            wl.release_all()
        except Exception:
            pass


class WindowLocks:
    """Cross-process per-hwnd coordination for concurrent winhands MCP sessions (Claude/Antigravity/Velox).
    Layer 1: Windows named kernel mutex (`Local\\winhands-hwnd-<h>`) serializes every run/observe step on the
    same window and auto-recovers immediately if a holder crashes (`WAIT_ABANDONED`).
    Layer 2: Lightweight lease JSON in `%LOCALAPPDATA%\\winhands\\locks\\` publishes live ownership (`busy`/`idle`)
    so windows() flags active peers, observe() warns on overlap, and release_ghosts() never minimizes a window
    another live winhands session is actively driving."""

    def __init__(self, lock_dir=None, prefix="Local\\winhands", timeout=None, claim_ttl=None):
        self._dir = pathlib.Path(lock_dir) if lock_dir is not None else None
        self._prefix = prefix
        self._timeout = LOCK_TIMEOUT if timeout is None else float(timeout)
        self._claim_ttl = CLAIM_TTL if claim_ttl is None else float(claim_ttl)
        self._held = {}       # hwnd -> (mutex_handle, owner_tid)
        self._claimed = set() # hwnds whose lease file this process wrote
        self._notices = {}    # hwnd -> one-shot coordination note surfaced in observe()
        self._rlock = threading.RLock()
        self._atexit_done = False

    def _ensure_atexit(self):
        if not self._atexit_done:
            self._atexit_done = True
            atexit.register(_cleanup_locks, weakref.ref(self))

    def _lock_dir(self):
        return self._dir if self._dir is not None else (winapi._GHOST_DIR / "locks")

    def _file(self, h):
        return self._lock_dir() / f"hwnd-{int(h)}.json"

    def read_claim(self, h, ignore_self=True):
        """Active lease metadata for hwnd, or None if free / expired / owner PID is dead (pruned automatically)."""
        if not h:
            return None
        f = self._file(h)
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            pid = int(data.get("pid", 0))
            ts = float(data.get("ts", 0.0))
        except (TypeError, ValueError):
            return None
        if ignore_self and pid == os.getpid():
            return None
        if not pid or not winapi._alive_pid(pid):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        age = max(0.0, time.time() - ts)
        st = data.get("state", "idle")
        if st != "busy" and age > self._claim_ttl:
            if age > self._claim_ttl * 4:
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
            return None
        return {"pid": pid, "hwnd": int(h), "state": st, "ts": ts, "age": age, "title": str(data.get("title") or "")}

    def _write_claim(self, h, state, title=""):
        try:
            d = self._lock_dir()
            d.mkdir(parents=True, exist_ok=True)
            dst = self._file(h)
            tmp = d / f"hwnd-{int(h)}.{os.getpid()}.tmp"
            payload = {"pid": os.getpid(), "hwnd": int(h), "state": state, "ts": time.time(),
                       "title": _clip(title or winapi._title(h), 80)}
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, dst)
        except OSError:
            pass

    def _remove_claim(self, h, locked=False):
        f = self._file(h)

        def _unlink_if_mine():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if int(data.get("pid", 0)) == os.getpid():
                    f.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass

        if locked:
            _unlink_if_mine()
            return
        hm = winapi._mk.CreateMutexW(None, False, f"{self._prefix}-hwnd-{int(h)}")
        if not hm:
            _unlink_if_mine()
            return
        acquired = False
        try:
            rc = winapi._mk.WaitForSingleObject(hm, 0)
            if rc in (0, 0x00000080):  # WAIT_OBJECT_0 | WAIT_ABANDONED: safe against concurrent acquirer
                acquired = True
                _unlink_if_mine()
        finally:
            if acquired:
                winapi._mk.ReleaseMutex(hm)
            winapi._mk.CloseHandle(hm)

    def acquire(self, h, stop=None, timeout=None):
        """Acquire exclusive cross-process execution lock for hwnd (re-entrant on the same thread)."""
        h = int(h or 0)
        if h <= 0:
            return None
        tid = threading.get_ident()
        with self._rlock:
            held = self._held.get(h)
            if held and held[1] == tid:
                return None
        prev = self.read_claim(h, ignore_self=True)
        hm = winapi._mk.CreateMutexW(None, False, f"{self._prefix}-hwnd-{h}")
        if not hm:
            return None
        wait_s = self._timeout if timeout is None else float(timeout)
        t0 = time.monotonic()
        deadline = t0 + max(0.0, wait_s)
        acquired = False
        abandoned = False
        try:
            while True:
                if stop:
                    stop()
                rem_ms = max(0, min(50, int((deadline - time.monotonic()) * 1000)))
                rc = winapi._mk.WaitForSingleObject(hm, rem_ms)
                if rc == 0:
                    acquired = True
                    break
                if rc == 0x00000080:  # WAIT_ABANDONED: previous holder crashed
                    acquired = True
                    abandoned = True
                    break
                if time.monotonic() >= deadline:
                    break
        except BaseException:
            winapi._mk.CloseHandle(hm)
            raise
        if not acquired:
            winapi._mk.CloseHandle(hm)
            holder = self.read_claim(h, ignore_self=True) or prev
            who = f"pid={holder['pid']}" if holder else "another winhands session"
            title = _clip((holder.get("title") if holder else "") or winapi._title(h), 60)
            label = f" ({title!r})" if title else ""
            raise common.WindowBusy(f"window hwnd={h}{label} is busy ({who} held the lock for {wait_s:.1f}s); "
                             "retry or target a separate window/tab")
        waited = time.monotonic() - t0  # before the lease is written: a slow disk is not another session
        with self._rlock:
            self._ensure_atexit()
            self._held[h] = (hm, tid)
            self._claimed.add(h)
        self._write_claim(h, "busy")
        msg = None
        if abandoned:
            msg = f"recovered abandoned lock on hwnd={h} (previous winhands session exited unexpectedly)"
        elif waited >= 0.05:
            who = f"pid={prev['pid']}" if prev else "another winhands session"
            msg = f"waited {waited:.1f}s for {who} to finish on hwnd={h}"
        elif prev:
            msg = (f"window hwnd={h} was used {prev['age']:.1f}s ago by another winhands session (pid={prev['pid']}) "
                   "— actions are serialized; detach or open a separate window to work in parallel")
        if msg:
            self._notices[h] = msg
        return msg

    def release_run(self, clear_claims=False):
        """Release all execution mutexes held by the current thread; downgrade leases to idle or delete on done()."""
        tid = threading.get_ident()
        with self._rlock:
            mine = [(h, hm) for h, (hm, otid) in list(self._held.items()) if otid == tid]
            for h, hm in mine:
                self._held.pop(h, None)
                if clear_claims:
                    self._remove_claim(h, locked=True)
                    self._claimed.discard(h)
                else:
                    self._write_claim(h, "idle")
                winapi._mk.ReleaseMutex(hm)
                winapi._mk.CloseHandle(hm)
            if clear_claims:
                for h in list(self._claimed):
                    if h not in self._held:
                        self._remove_claim(h)
                        self._claimed.discard(h)
                self._notices.clear()

    def release_all(self):
        self.release_run(clear_claims=True)
        with self._rlock:
            for h in list(self._claimed):
                self._remove_claim(h)
            self._claimed.clear()
            self._notices.clear()

    def pop_notice(self, h):
        return self._notices.pop(int(h), None)

    def other_active(self, h):
        return self.read_claim(h, ignore_self=True)

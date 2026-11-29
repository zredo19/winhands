"""Read-only latency profile for winhands (normal mode): window enumeration, UIA tree/observe,
empty run() overhead, find(fresh=True), vision capture/resize/JPEG/OCR, and stdio cold start.

Never sends clicks or keys, never focuses/launches/closes apps, and never prints window content
(only clipped titles, exe names, counts, and timings; denylisted windows are skipped).

Usage:
    python bench/latency.py [--json] [--reps 3] [--cold-reps 1]
"""
import argparse, asyncio, ctypes, ctypes.wintypes as W, inspect, json, os, statistics, sys, time
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("WINHANDS_OVERLAY", "0")

from PIL import Image
from winhands import server, uia, vision

P = time.perf_counter
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.GetForegroundWindow.restype = W.HWND
_u32.IsIconic.argtypes, _u32.IsIconic.restype = (W.HWND,), W.BOOL
_u32.IsWindowVisible.argtypes, _u32.IsWindowVisible.restype = (W.HWND,), W.BOOL
_u32.GetWindowRect.argtypes, _u32.GetWindowRect.restype = (W.HWND, ctypes.POINTER(W.RECT)), W.BOOL
_u32.GetWindowTextW.argtypes, _u32.GetWindowTextW.restype = (W.HWND, W.LPWSTR, ctypes.c_int), ctypes.c_int
_u32.GetWindowThreadProcessId.argtypes = (W.HWND, ctypes.POINTER(W.DWORD))
_k32.OpenProcess.argtypes, _k32.OpenProcess.restype = (W.DWORD, W.BOOL, W.DWORD), W.HANDLE
_k32.QueryFullProcessImageNameW.argtypes = (W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD))
_k32.CloseHandle.argtypes = (W.HANDLE,)
_WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
_u32.EnumWindows.argtypes, _u32.EnumWindows.restype = (_WNDENUMPROC, W.LPARAM), W.BOOL


def _ms(fn, reps=1):
    vals, res = [], None
    for _ in range(max(1, reps)):
        t0 = P()
        res = fn()
        vals.append((P() - t0) * 1000)
    return {"med": round(statistics.median(vals), 2), "min": round(min(vals), 2),
            "max": round(max(vals), 2), "n": len(vals)}, res


def _fmt(stat):
    if not stat:
        return "n/a"
    return f"{stat['med']:7.1f} ms (min {stat['min']:.1f}, max {stat['max']:.1f}, n={stat['n']})"


def _clip(s, n=38):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n] + "…"


def _top_hwnds():
    fn = getattr(uia, "_top_hwnds", None)
    if callable(fn):
        return fn()
    out = []
    cb = _WNDENUMPROC(lambda h, _: (out.append(h) if _u32.IsWindowVisible(h) else None, True)[1])
    _u32.EnumWindows(cb, 0)
    return out


def _win_rect(hwnd):
    r = W.RECT()
    if not _u32.GetWindowRect(hwnd, ctypes.byref(r)):
        return (0, 0, 0, 0)
    return r.left, r.top, r.right, r.bottom


def _win_title(hwnd):
    fn = getattr(uia, "_title", None)
    if callable(fn):
        return fn(hwnd)
    buf = ctypes.create_unicode_buffer(512)
    _u32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _exe_of_hwnd(hwnd, pid=None):
    if pid is None:
        dw = W.DWORD()
        _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(dw))
        pid = dw.value
    fn = getattr(uia, "_exe", None)
    if callable(fn):
        try:
            return fn(pid)
        except Exception:
            pass
    hp = _k32.OpenProcess(0x1000, False, pid)
    if not hp:
        return ""
    try:
        buf, n = ctypes.create_unicode_buffer(260), W.DWORD(260)
        ok = _k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n))
        return os.path.basename(buf.value).lower() if ok else ""
    finally:
        _k32.CloseHandle(hp)


def _deny_terms():
    extra = [x.strip().lower() for x in os.environ.get("WINHANDS_DENY", "").split(",") if x.strip()]
    return [x.lower() for x in getattr(server, "DENY", ())] + extra


def _is_denied(d, w, title, exe):
    hay = f"{title} {exe}".lower()
    if any(term in hay for term in _deny_terms()):
        return True
    guard = getattr(d, "_guard", None)
    if callable(guard):
        try:
            guard(w)
        except Exception:
            return True
    return False


def _call_compat(fn, *args, **kwargs):
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
            allowed = {p.name for p in params}
            kwargs = {k: v for k, v in kwargs.items() if k in allowed}
        if not any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
            pos = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                                   inspect.Parameter.POSITIONAL_OR_KEYWORD)]
            args = args[:len(pos)]
    except (TypeError, ValueError):
        pass
    return fn(*args, **kwargs)


def _candidates(d, wins_obj):
    fg = _u32.GetForegroundWindow()
    items = list(wins_obj.items()) if isinstance(wins_obj, dict) else []
    if not items:
        for h in _top_hwnds():
            try:
                w = d.auto.ControlFromHandle(h)
                if w:
                    items.append((h, w))
            except Exception:
                continue
    out = []
    usable = getattr(d, "_usable", None)
    for h, w in items:
        try:
            if _u32.IsIconic(h) or (callable(usable) and not usable(w)):
                continue
            title = getattr(w, "Name", None) or _win_title(h)
            pid = getattr(w, "ProcessId", None)
            exe = _exe_of_hwnd(h, pid)
            if _is_denied(d, w, title, exe):
                continue
            l, t, r, b = _win_rect(h)
            area = max(0, r - l) * max(0, b - t)
            out.append((h == fg, area, h, w, title, exe))
        except Exception:
            continue
    out.sort(key=lambda c: (not c[0], -c[1]))
    return out[:7]


def _profile_worker(reps):
    d = server.state["desk"]
    report = {"enumeration": {}, "windows": [], "empty_run": [], "find_fresh": [], "vision": {}}

    if hasattr(d, "auto"):
        s, kids = _ms(lambda: d.auto.GetRootControl().GetChildren(), reps)
        report["enumeration"]["uia_root"] = {**s, "count": len(kids)}
    s, tops = _ms(_top_hwnds, reps)
    report["enumeration"]["win32_enum"] = {**s, "count": len(tops)}
    wins_obj = {}
    if hasattr(d, "_wins"):
        s, wins_obj = _ms(d._wins, reps)
        report["enumeration"]["desk_wins"] = {**s, "count": len(wins_obj)}
    if hasattr(d, "windows"):
        s, _ = _ms(d.windows, min(reps, 3))
        report["enumeration"]["desk_windows"] = s

    cands = _candidates(d, wins_obj)
    for is_fg, _, h, w, title, exe in cands:
        row = {"hwnd": h, "title": _clip(title), "exe": _clip(exe, 18), "foreground": bool(is_fg)}
        try:
            if hasattr(w, "Element") and hasattr(d, "cr") and hasattr(d, "_walk"):
                sb, el = _ms(lambda: w.Element.BuildUpdatedCache(d.cr))
                sw, raw = _ms(lambda: d._walk(el))
                n_raw = len(uia.flatten(raw)) if hasattr(uia, "flatten") else None
                row["build_ms"] = sb["med"]
                row["walk_ms"] = sw["med"]
                row["raw_nodes"] = n_raw
                if n_raw is not None:
                    row["us_per_node"] = round(sw["med"] * 1000 / max(1, n_raw), 1)
            if hasattr(d, "_tree"):
                st, _ = _ms(lambda: d._tree(w))
                row["tree_ms"] = st["med"]
            if hasattr(d, "_popups"):
                sp, _ = _ms(lambda: d._popups(w))
                row["popups_ms"] = sp["med"]
            so, info = _ms(lambda: d.observe(h))
            text_len = len(info.get("text", "")) if isinstance(info, dict) else 0
            canvas = info.get("canvas") if isinstance(info, dict) else None
            if canvas is None and hasattr(d, "is_canvas"):
                canvas = d.is_canvas(h)
            row.update({"observe_ms": so["med"], "chars": text_len, "tokens_est": round(text_len / 3.5),
                        "canvas": bool(canvas)})
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {_clip(e, 60)}"
        report["windows"].append(row)

    # Empty run('1+1') breakdown (read-only hooks)
    acc = defaultdict(list)
    restores = []

    def wrap(owner, name, key=None):
        orig = getattr(owner, name, None)
        if not callable(orig):
            return
        k = key or name

        def fn(*a, **kw):
            t0 = P()
            try:
                return orig(*a, **kw)
            finally:
                acc[k].append((P() - t0) * 1000)

        setattr(owner, name, fn)
        restores.append((owner, name, orig))

    for name in ("mark", "after_action", "route_note", "_wins", "_tree", "_popups", "resolve"):
        wrap(d, name)
    if hasattr(server, "HOOKS"):
        wrap(server.HOOKS, "start", "hooks.start")
        wrap(server.HOOKS, "stop", "hooks.stop")
    real_sleep = uia.time.sleep

    def sleep_acc(sec):
        t0 = P()
        real_sleep(sec)
        acc["time.sleep"].append((P() - t0) * 1000)

    uia.time.sleep = sleep_acc
    try:
        targets = [r["hwnd"] for r in report["windows"] if "error" not in r][:4] or [None]
        for idx, h in enumerate(targets):
            if h is not None:
                d.observe(h)
                label_title = report["windows"][idx]["title"]
                label_exe = report["windows"][idx]["exe"]
            else:
                label_title, label_exe = "(no window)", "-"
            acc.clear()
            tot, _ = _ms(lambda: _call_compat(server._exec, "1+1", False), max(reps, 3))
            n = tot["n"]
            parts = {k: {"ms_per_run": round(sum(v) / n, 1), "calls_per_run": round(len(v) / n, 1),
                         "med_ms": round(statistics.median(v), 1)}
                     for k, v in acc.items() if v}
            report["empty_run"].append({"title": label_title, "exe": label_exe, "total": tot, "parts": parts})
    finally:
        uia.time.sleep = real_sleep
        for owner, name, orig in restores:
            setattr(owner, name, orig)

    # find(fresh=True)
    for row in [r for r in report["windows"] if "error" not in r][:3]:
        d.observe(row["hwnd"])
        sf, _ = _ms(lambda: _call_compat(d.find, name="zzz-no-existe-zzz", raw=True, fresh=True), reps)
        report["find_fresh"].append({"title": row["title"], "exe": row["exe"], "stat": sf})

    # Vision capture / resize / JPEG / OCR
    v = report["vision"]
    img = None
    valid = [r for r in report["windows"] if "error" not in r]
    if valid:
        h = valid[0]["hwnd"]
        v["target"] = {"hwnd": h, "title": valid[0]["title"], "exe": valid[0]["exe"],
                       "foreground": valid[0]["foreground"]}
        try:
            spw, (img, box) = _ms(lambda: vision.grab_window(h), reps)
            v["grab_window"] = {**spw, "size": list(img.size)}
        except Exception as e:
            v["grab_window_error"] = f"{type(e).__name__}: {_clip(e, 60)}"
            box = _win_rect(h)
        try:
            desk = vision.desktop()
            clipped = (max(box[0], desk[0]), max(box[1], desk[1]), min(box[2], desk[2]), min(box[3], desk[3]))
            if clipped[2] > clipped[0] and clipped[3] > clipped[1]:
                v["screen_grab"], _ = _ms(lambda: vision._screen(clipped), reps)
        except Exception as e:
            v["screen_grab_error"] = f"{type(e).__name__}: {_clip(e, 60)}"
        try:
            v["capture"], _ = _ms(lambda: vision.capture(None, hwnd=h), reps)
        except Exception as e:
            v["capture_error"] = f"{type(e).__name__}: {_clip(e, 60)}"
        try:
            v["make_shot"], _ = _ms(lambda: vision.make_shot(None, 1280, False, None, hwnd=h), reps)
        except Exception as e:
            v["make_shot_error"] = f"{type(e).__name__}: {_clip(e, 60)}"
        try:
            so1, _ = _ms(lambda: vision.ocr(None, hwnd=h), 1)
            so2, lines = _ms(lambda: vision.ocr(None, hwnd=h), min(reps, 2))
            v["ocr"] = {"first_ms": so1["med"], "warm": so2, "lines": len(lines)}
        except Exception as e:
            v["ocr_error"] = f"{type(e).__name__}: {_clip(e, 60)}"

    if img is None:
        from PIL import ImageDraw
        img = Image.new("RGB", (1938, 1038), (245, 245, 245))
        dr = ImageDraw.Draw(img)
        for y in range(40, 960, 48):
            dr.rectangle((40, y, 1880, y + 32), fill=(230, 232, 236))
            dr.text((56, y + 8), f"Synthetic benchmark line {y}: 1280x686 latency check", fill=(20, 20, 20))
        v["synthetic_source"] = list(img.size)
    w2, h2, s = vision.fit(img.width, img.height, 1280)
    v["resize"] = {"from": [img.width, img.height], "to": [w2, h2], "filters": {}}
    small = img
    for nm, rs in (("HAMMING", Image.Resampling.HAMMING), ("LANCZOS", Image.Resampling.LANCZOS),
                   ("BOX", Image.Resampling.BOX)):
        sr, resized = _ms(lambda rs=rs: img.resize((w2, h2), rs) if s > 1 else img, reps)
        v["resize"]["filters"][nm] = sr
        if nm == "HAMMING":
            small = resized
    v["jpeg"] = {}
    for q in (60, 45, 35):
        sj, jb = _ms(lambda: vision._jpeg(small, q), reps)
        v["jpeg"][str(q)] = {**sj, "kb": round(len(jb) / 1024, 1)}
    v["tokens"] = {str(edge): vision.tokens(*vision.fit(img.width, img.height, edge)[:2])
                   for edge in (1280, 1024, 768)}
    if "ocr" not in v:
        try:
            so1, _ = _ms(lambda: vision.ocr_image(small, 1.0), 1)
            so2, _ = _ms(lambda: vision.ocr_image(small, 1.0), min(reps, 2))
            v["ocr_synthetic"] = {"first_ms": so1["med"], "warm": so2}
        except Exception as e:
            v["ocr_error"] = f"{type(e).__name__}: {_clip(e, 60)}"
    return report


async def _cold_once(label, extra_env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**os.environ, "WINHANDS_OVERLAY": "0", **extra_env}
    params = StdioServerParameters(command=sys.executable, args=["-m", "winhands"], env=env, cwd=ROOT)
    with open(os.devnull, "w", encoding="utf-8") as devnull:
        t0 = P()
        async with stdio_client(params, errlog=devnull) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            t1 = P()
            tools = (await s.list_tools()).tools
            t2 = P()
            await s.call_tool("observe", {"mode": "windows"})
            t3 = P()
            await s.call_tool("observe", {"mode": "windows"})
            t4 = P()
            await s.call_tool("run", {"code": "1+1"})
            t5 = P()
    chars = sum(len(t.description or "") for t in tools)
    return {"label": label, "initialize_ms": round((t1 - t0) * 1000, 1),
            "list_tools_ms": round((t2 - t1) * 1000, 1), "observe1_ms": round((t3 - t2) * 1000, 1),
            "observe2_ms": round((t4 - t3) * 1000, 1), "run_empty_ms": round((t5 - t4) * 1000, 1),
            "desc_chars": chars, "desc_tokens_est": round(chars / 3.5)}


async def _cold_suite(cold_reps):
    rows = []
    for _ in range(cold_reps):
        rows.append(await _cold_once("python -m winhands", {}))
        rows.append(await _cold_once("python -m winhands (OPENBLAS=1)", {"OPENBLAS_NUM_THREADS": "1"}))
    return rows


def _print_table(rep):
    print(f"init worker (import uiautomation + Desk): {rep['init_worker_ms']:.0f} ms\n")
    print("== 1. window enumeration ==")
    for k, label in (("uia_root", "UIA root.GetChildren()"), ("win32_enum", "Win32 EnumWindows"),
                     ("desk_wins", "Desk._wins()"), ("desk_windows", "Desk.windows()")):
        if k in rep["enumeration"]:
            e = rep["enumeration"][k]
            extra = f"  -> {e['count']}" if "count" in e else ""
            print(f"{label:28s} {_fmt(e)}{extra}")

    print("\n== 2. UIA tree / observe per window (denylist skipped, no content) ==")
    if not rep["windows"]:
        print("  (no visible usable windows on current desktop)")
    else:
        print(f"{'window':40s} {'exe':18s} {'build':>7s} {'walk':>7s} {'nodes':>6s} {'us/nd':>7s} "
              f"{'_tree':>7s} {'popups':>7s} {'observe':>8s} {'chars':>6s} {'tok~':>5s}")
        for r in rep["windows"]:
            if "error" in r:
                print(f"{r['title']:40s} {r['exe']:18s} ERROR {r['error']}")
                continue
            g = lambda k, w=7: f"{r[k]:{w}.0f}" if k in r and r[k] is not None else f"{'-':>{w}s}"
            gi = lambda k, w=6: f"{r[k]:{w}d}" if k in r and r[k] is not None else f"{'-':>{w}s}"
            gu = f"{r['us_per_node']:7.1f}" if r.get("us_per_node") is not None else f"{'-':>7s}"
            flags = ("  <- fg" if r.get("foreground") else "") + ("  canvas" if r.get("canvas") else "")
            print(f"{r['title']:40s} {r['exe']:18s} {g('build_ms')} {g('walk_ms')} {gi('raw_nodes')} "
                  f"{gu} {g('tree_ms')} {g('popups_ms')} {g('observe_ms', 8)} "
                  f"{gi('chars')} {gi('tokens_est', 5)}{flags}")

    print("\n== 3. fixed cost of run('1+1') ==")
    if not rep["empty_run"]:
        print("  (skipped: no target window)")
    for er in rep["empty_run"]:
        print(f"\n{er['title']} ({er['exe']}): {_fmt(er['total'])}")
        for k, p in er["parts"].items():
            print(f"    {k:13s} {p['ms_per_run']:7.1f} ms/run  "
                  f"({p['calls_per_run']:.1f} calls/run, {p['med_ms']:.1f} ms med)")

    print("\n== 4. find(fresh=True) ==")
    if not rep["find_fresh"]:
        print("  (skipped: no target window)")
    for f in rep["find_fresh"]:
        print(f"{f['title']:40s} {_fmt(f['stat'])}")

    print("\n== 5. vision (capture / resize / JPEG / OCR) ==")
    v = rep["vision"]
    if "target" in v:
        t = v["target"]
        print(f"target: {t['title']} ({t['exe']}) fg={t['foreground']}")
    for k, label in (("grab_window", "grab_window (PrintWindow)"), ("screen_grab", "_screen (mss BitBlt)"),
                     ("capture", "capture(hwnd=target)"), ("make_shot", "make_shot(hwnd=target)")):
        if k in v:
            sz = f" {tuple(v[k]['size'])}" if "size" in v[k] else ""
            print(f"{label:28s} {_fmt(v[k])}{sz}")
        elif f"{k}_error" in v:
            print(f"{label:28s} skipped ({v[f'{k}_error']})")
    rs = v.get("resize", {})
    if rs:
        print(f"resize {tuple(rs['from'])} -> {tuple(rs['to'])}:")
        for nm, st in rs["filters"].items():
            print(f"    {nm:10s} {_fmt(st)}")
    for q, st in v.get("jpeg", {}).items():
        print(f"jpeg q={q:2s}:                   {_fmt(st)}  {st['kb']:.1f} KB")
    if "tokens" in v:
        print("vision tokens: " + ", ".join(f"{k}={val}" for k, val in v["tokens"].items()))
    if "ocr" in v:
        o = v["ocr"]
        print(f"ocr window: first {o['first_ms']:.0f} ms, warm {_fmt(o['warm'])} ({o['lines']} lines)")
    elif "ocr_synthetic" in v:
        o = v["ocr_synthetic"]
        print(f"ocr synthetic: first {o['first_ms']:.0f} ms, warm {_fmt(o['warm'])}")
    elif "ocr_error" in v:
        print(f"ocr skipped ({v['ocr_error']})")

    print("\n== 6. stdio cold start ==")
    if not rep["cold_start"]:
        print("  (skipped)")
    for c in rep["cold_start"]:
        print(f"{c['label']:34s} init {c['initialize_ms']:6.0f} ms | 1st obs {c['observe1_ms']:5.0f} ms | "
              f"2nd {c['observe2_ms']:4.0f} ms | run('1+1') {c['run_empty_ms']:5.0f} ms | "
              f"desc {c['desc_chars']} chars (~{c['desc_tokens_est']} tok)")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only latency profile for winhands.")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of tables.")
    ap.add_argument("--reps", type=int, default=3, help="Repetitions per micro-benchmark.")
    ap.add_argument("--cold-reps", type=int, default=1, help="Repetitions for stdio cold start (0 to skip).")
    args = ap.parse_args(argv)

    t0 = P()
    server._submit(lambda: None)
    init_ms = round((P() - t0) * 1000, 1)
    rep = {"init_worker_ms": init_ms}
    rep.update(server._submit(lambda: _profile_worker(args.reps), timeout=300))
    rep["cold_start"] = asyncio.run(_cold_suite(args.cold_reps)) if args.cold_reps > 0 else []
    server.EXEC.shutdown(wait=False)

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        _print_table(rep)


if __name__ == "__main__":
    main()

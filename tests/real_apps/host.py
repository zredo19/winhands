"""Runs a scenario of child.py where the user cannot see or lose anything: on a desktop that is never shown, and in a job
that ends every process it started. The clipboard belongs to the window station, so a scenario that pastes runs in a
station of its own; the others stay in the user's one, where windows are drawn as usual, and may not use the clipboard."""
import ctypes
import json
import os
import pathlib
import subprocess
import sys

import win32api
import win32con
import win32event
import win32job
import win32process
import win32security
import win32service

HERE = pathlib.Path(__file__).resolve().parent
CSC = pathlib.Path(os.environ.get("SystemRoot", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
CHROME = next((p for p in (
    pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
    pathlib.Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe")
    if p.exists()), None)


def build_app(folder):
    exe = folder / "app.exe"
    r = subprocess.run([str(CSC), "/nologo", "/target:winexe", f"/out:{exe}", "/r:System.Windows.Forms.dll",
                        "/r:System.Drawing.dll", str(HERE / "app.cs")], capture_output=True, text=True, errors="replace")
    assert exe.exists(), r.stdout + r.stderr
    return exe


def _hidden_desktop(name, own_clipboard):
    """-> (what to keep open, "station\\desktop"). The station of this process is put back at once."""
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = 1
    ours = station = win32service.GetProcessWindowStation()
    if own_clipboard:
        station = win32service.CreateWindowStation(None, 0, win32con.MAXIMUM_ALLOWED, sa)
    where = win32service.GetUserObjectInformation(station, win32con.UOI_NAME)
    assert (where.lower() == "winsta0") != own_clipboard
    if own_clipboard:
        station.SetProcessWindowStation()
    try:
        desk = win32service.CreateDesktop(name, 0, win32con.GENERIC_ALL, sa)
    finally:
        if own_clipboard:
            ours.SetProcessWindowStation()
    return (station, desk), f"{where}\\{name}"


def run(scenario, folder, app=None, timeout=60, own_clipboard=False, **args):
    """-> what the scenario returned. `folder` is its working folder, LOCALAPPDATA and home."""
    name = f"whreal{os.getpid()}"
    keep, desktop = _hidden_desktop(name, own_clipboard)
    out = folder / "out.json"
    env = {**os.environ, "WH_DESKTOP": desktop, "WH_OUT": str(out), "WH_OWN_CLIPBOARD": str(int(own_clipboard)),
           "WH_APP": str(app or ""), "WH_CHROME": str(CHROME),
           "LOCALAPPDATA": str(folder), "USERPROFILE": str(folder), "WINHANDS_BROWSER_HOME": str(folder / "browser"), "WINHANDS_OVERLAY": "0",
           "WINHANDS_WATCHDOG": "0", "WINHANDS_VIRTUAL": "1", "WINHANDS_SHARED": "1"}
    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    si = win32process.STARTUPINFO()
    si.lpDesktop = desktop
    cmd = subprocess.list2cmdline([sys.executable, str(HERE / "child.py"), scenario, json.dumps(args)])
    proc, thread, _, _ = win32process.CreateProcess(
        None, cmd, None, None, False, win32con.CREATE_NO_WINDOW | win32con.CREATE_SUSPENDED, env, str(folder), si)
    try:
        win32job.AssignProcessToJobObject(job, proc)
        win32process.ResumeThread(thread)
        done = win32event.WaitForSingleObject(proc, timeout * 1000) == 0
    finally:
        win32job.TerminateJobObject(job, 1)
        win32api.CloseHandle(job)
        keep[1].CloseDesktop()
    log = folder / "child.log"
    said = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    assert out.exists(), f"{scenario}: {'no result' if done else 'timed out'}\n{said}"
    got = json.loads(out.read_text(encoding="utf-8"))
    assert "error" not in got, f"{got['error']}\n{said}"
    return got

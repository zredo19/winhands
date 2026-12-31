"""Desk: start programs and wait for their windows."""
import os, re, shutil, subprocess, time
try:
    import winreg
except ImportError:
    winreg = None

from . import browser, common, focus, inputs, parking, winapi


class AppsMixin:
    def app(self, cmd, title=None, timeout=15.0, background=False):
        """Launch a program / path / URI (e.g. shell:AppsFolder\\<AUMID>) and target its window."""
        ok, exists = bool(self.__dict__.get("confirmed")), os.path.exists(cmd)
        if not exists:  # %LOCALAPPDATA%\x.exe, as cmd.exe reads it (os.path.expandvars also takes PowerShell's $path)
            cmd = re.sub(r"%([^%]+)%", lambda m: os.environ.get(m[1], m[0]), cmd)
            exists = os.path.exists(cmd)
        if not ok and not exists and common.runs_commands(cmd):
            raise common.GuardBlocked(f"app({cmd!r}) would run commands: ask the user, then run(..., confirm=True)")
        if re.match(r"\s*https?:", cmd, re.I):
            raise ValueError("app() does not open web pages: open_url('https://...') opens one in the background")
        self.acted = True
        before = set(winapi._top_hwnds()) - self.hidden
        fg0 = winapi._u32.GetForegroundWindow()
        keep = inputs.virtual and not inputs.consent and parking._user_window(fg0)  # the user's game/video/work stays in front
        if re.match(r"^[a-z][a-z0-9+.-]+:", cmd, re.I):  # (one letter is a drive)
            os.startfile(cmd)  # URI / shell: activation runs outside our process tree
        else:
            self._spawn(f'"{cmd}"' if exists else cmd, show=7 if background else 4 if keep else None,
                        **({"shell": True} if ok else {}))
        end = time.time() + timeout
        transient = None
        tl = title.lower() if title else None
        use_win32 = "_wins" not in self.__dict__ and getattr(self, "auto", None) is not None
        while time.time() < end:
            self.stop()
            new = []
            if use_win32:
                for h in winapi._top_hwnds():
                    if h in before or h in self.hidden:
                        continue
                    nm = winapi._title(h)
                    if not nm and not winapi._modal(h):
                        continue
                    if winapi._exe(winapi._pid(h)).lower() in common.SHELL_HOSTS:
                        continue
                    if tl and tl not in nm.lower():
                        continue
                    w = self.auto.ControlFromHandle(h)
                    if w is not None:
                        new.append((h, w, nm))
                        break
            else:
                for h, w in self._wins().items():
                    if h in before or not self._usable(w):
                        continue
                    nm = self._win_name(w, h)
                    if not tl or tl in nm.lower():
                        new.append((h, w, nm))
            if new:
                h, w, nm = new[0]
                self._guard(w)
                was_alive = self._alive(w)
                note = ""
                if background:
                    self.minimize(h)
                if keep:
                    note = self._keep_front(fg0, h, before)
                elif background:
                    pass
                elif not inputs.virtual:
                    try:
                        self._front(w)
                    except Exception as e:  # keep going (the window exists) but say it is not in front
                        note = f" (not brought to front: {e})"
                dead = was_alive and not self._alive(w)
                final_name = None
                if not dead:
                    try:
                        final_name = w.Name or nm
                    except Exception:
                        dead = not self._alive(w)
                        final_name = winapi._title(h) or nm
                if dead:
                    # Transient window (single-instance browser handoff or splash screen): never point self.win
                    # at a dead window or crash with COMError reading w.Name.
                    before.add(h)
                    transient = nm or transient or cmd
                    end = min(end, time.time() + 0.6)
                    continue
                self.win = w
                self.before = set(winapi._top_hwnds()) - self.hidden
                return (final_name or nm) + note
            time.sleep(0.08)
        if transient is not None:
            self.before = set(winapi._top_hwnds()) - self.hidden
            if self._alive(self.win):
                prev = self._win_name(self.win, self.win.NativeWindowHandle)
                return f"{prev or transient} (handed off to existing window)"
            return f"{transient} (transient window closed)"
        raise TimeoutError(f"no new window after launching {cmd!r}")

    def _until(self, ok, timeout):
        end = time.monotonic() + timeout
        while not ok():
            self.stop()
            if time.monotonic() >= end:
                return False
            time.sleep(0.03)
        return True

    def _until_titled(self, h, timeout, mark):
        """The page has loaded: its window has a title, and it has not changed for 0.6 s (redirections). False also when
        its tab was closed and the page of winhands (mark) is in view again."""
        end, last, since = time.monotonic() + timeout, None, 0.0
        while time.monotonic() < end:
            self.stop()
            if not winapi._u32.IsWindow(h):
                raise inputs.TargetClosed("the window that was opening the address was closed: the page is gone")
            t, now = winapi._title(h), time.monotonic()
            if t != last:
                last, since = t, now
            elif not browser._no_page_yet(t) and now - since >= 0.6:
                return not t.startswith(mark)
            time.sleep(0.03)
        return False

    def wait_window(self, title=None, exe=None, timeout=30.0):
        """Block until a top-level window matching title substring and/or exe name exists, then target it."""
        t, e, end = (title or "").lower(), (exe or "").lower(), time.time() + timeout
        use_win32 = "_wins" not in self.__dict__ and getattr(self, "auto", None) is not None
        hidden = self.__dict__.get("hidden") or ()
        while True:
            self.stop()
            if use_win32:
                for h in winapi._top_hwnds():
                    if h in hidden:
                        continue
                    nm = winapi._title(h)
                    if not nm or (t and t not in nm.lower()):
                        continue
                    ex = winapi._exe(winapi._pid(h)).lower()
                    if ex in common.SHELL_HOSTS or (e and ex != e):
                        continue
                    w = self.auto.ControlFromHandle(h)
                    if w is not None:
                        self._guard(w)
                        self.win = w
                        return self._win_name(w, h) or nm
            else:
                for w in self._wins().values():
                    try:
                        ok = self._usable(w) and t in (w.Name or "").lower() and (not e or winapi._exe(w.ProcessId).lower() == e)
                    except Exception:
                        continue
                    if ok:
                        self._guard(w)
                        self.win = w
                        return w.Name
            if time.time() >= end:
                break
            time.sleep(0.08)
        raise TimeoutError(f"no window title~{title!r} exe={exe!r} after {timeout}s")

    reclaim = None  # reclaim(hwnd) -> bool: the server's FocusGuard way past Windows' foreground lock

    def _keep_front(self, fg0, h, before=()):
        """app() opened a window while the user has another one in front (a game, a video, their work): if the new
        window took the foreground, hand it back (retrying briefly while Chromium finishes activating); if it shows
        on top, put it right behind the user's window. A window the user switched to meanwhile is theirs: followed."""
        for _ in range(4):
            time.sleep(0.12)
            fg = winapi._u32.GetForegroundWindow()
            if before and fg and fg != fg0 and fg in before and fg != h and parking._user_window(fg) and inputs.user_idle() < 1.5:
                fg0 = fg
            if winapi._u32.IsWindow(fg0) and fg != fg0:
                if not focus._give_foreground(fg0) and self.reclaim:
                    self.reclaim(fg0)
            if winapi._u32.IsWindow(h) and not winapi._u32.IsIconic(h):
                winapi._slot_behind(h, fg0, 0, 0, 0, 0, 0x0013)  # SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE (never promotes to TOPMOST)
            if winapi._u32.GetForegroundWindow() == fg0:
                return " (opened behind the user's window: work on it in the background)"
        return f" (it took the screen from the user's {winapi._title(fg0)!r}: could not give it back)"

    @staticmethod
    def _resolve_app_cmd(cmd):
        """Resolve bare executables registered in Windows App Paths (e.g. brave.exe, chrome.exe, msedge.exe,
        winword.exe) that are not on %PATH%, so WMI Win32_Process.Create launches them on the first try."""
        s = cmd.strip()
        if not s or s.startswith('"'):
            return cmd
        parts = s.split(None, 1)
        exe, rest = parts[0], parts[1] if len(parts) > 1 else ""
        if "\\" in exe or "/" in exe or os.path.exists(exe) or shutil.which(exe):
            return cmd
        cands = [exe] if "." in exe else [exe + ".exe", exe]
        if winreg is not None:
            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for name in cands:
                    try:
                        with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}") as k:
                            val, _ = winreg.QueryValueEx(k, None)
                            if val:
                                val = val.strip().strip('"')
                                if os.path.exists(val):
                                    return f'"{val}"' + (f" {rest}" if rest else "")
                    except OSError:
                        pass
        known = {
            "brave.exe": ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            "chrome.exe": ("Google", "Chrome", "Application", "chrome.exe"),
            "msedge.exe": ("Microsoft", "Edge", "Application", "msedge.exe"),
        }
        rel = known.get(cands[0].lower())
        if rel:
            for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
                if base:
                    p = os.path.join(base, *rel)
                    if os.path.exists(p):
                        return f'"{p}"' + (f" {rest}" if rest else "")
        return cmd

    @staticmethod
    def _spawn(cmd, show=None, shell=False):
        """Launch outside our process tree: MCP clients put the server in a kill-on-close job, so
        a plain child app would die (unsaved work included) when the session ends. Never inherit
        our stdio either: under MCP stdio it would corrupt/hold the protocol pipe.
        show: nCmdShow for the app's first window (4 SW_SHOWNOACTIVATE, 7 SW_SHOWMINNOACTIVE); apps may ignore it.
        shell=True lets cmd.exe read a line that is not a program ("start x", "a & b"): only with the user's yes."""
        cmd = AppsMixin._resolve_app_cmd(cmd)
        exe, rest = common.split_program(cmd)
        found = exe if os.path.isfile(exe) else shutil.which(exe)
        if not shell and found and found.lower().endswith((".cmd", ".bat")) and re.search(r"[&|<>^%\r\n]", rest):
            # Windows runs these through cmd.exe, which reads the arguments too, whoever starts them
            raise common.GuardBlocked(f"app({cmd!r}) has shell syntax: ask the user, then run(..., confirm=True)")
        try:  # WMI (WmiPrvSE) creates it in this session, outside any job we are in (nested
            # jobs make CREATE_BREAKAWAY_FROM_JOB silently keep the child in the inner job)
            import win32com.client
            wmi = win32com.client.GetObject("winmgmts:")
            inp = wmi.Get("Win32_Process").Methods_("Create").InParameters.SpawnInstance_()
            inp.CommandLine = cmd
            if show is not None:
                startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_()
                startup.ShowWindow = show
                inp.ProcessStartupInformation = startup
            if wmi.ExecMethod("Win32_Process", "Create", inp).ReturnValue == 0:
                return
        except Exception:
            pass
        io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        if found and rest and not shell and not found.lower().endswith((".exe", ".com", ".cmd", ".bat")):
            os.startfile(found, "open", rest, "", 1 if show is None else show)  # a script or document, with its program
            return
        if found and not shell:
            if not rest:  # one path and nothing else: cmd.exe opens a document, and asks for a program that needs an admin
                cmd, shell = f'"{found}"', True
            else:
                cmd = f'"{found}" {rest}'
        try:  # what WMI can't run: best effort breakaway
            subprocess.Popen(cmd, shell=shell, **io, creationflags=subprocess.DETACHED_PROCESS
                             | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError:
            try:
                subprocess.Popen(cmd, shell=shell, **io, creationflags=subprocess.DETACHED_PROCESS)
            except FileNotFoundError:
                raise FileNotFoundError(f"no program {exe!r}: give a path, a program on the PATH or an address like "
                                        "ms-settings:display") from None
            except OSError as e:
                if getattr(e, "winerror", 0) != 740 or not found:  # ERROR_ELEVATION_REQUIRED: Windows asks the user
                    raise
                os.startfile(found, "open", rest)

    def sh(self, cmd, timeout=30, confirm=None):
        """confirm is not a value of sh(): run(..., confirm=True) is what the user's yes allows."""
        if not self.confirmed:
            raise common.GuardBlocked("sh() runs shell commands: ask the user, then run(..., confirm=True)")
        utf8 = "try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false } catch {}\n"
        if common._FIRST_STATEMENT.match(cmd):
            utf8 = ""  # PowerShell takes these only as the first statement of a script
        r = subprocess.run(["powershell", "-NoProfile", "-Command", utf8 + cmd], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout)
        return (common._console_text(r.stdout) + common._console_text(r.stderr)).strip()[:2000]

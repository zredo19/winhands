using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public static class Win {
    [StructLayout(LayoutKind.Sequential)] public struct Point { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)] public struct Rect { public int Left, Top, Right, Bottom; }
    public delegate bool EnumProc(IntPtr hwnd, IntPtr data);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc proc, IntPtr data);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    public delegate void WinEventProc(IntPtr hook, uint evt, IntPtr hwnd, int obj, int child, uint thread, uint time);
    [DllImport("user32.dll")] public static extern IntPtr SetWinEventHook(uint first, uint last, IntPtr module, WinEventProc callback, uint process, uint thread, uint flags);
    [DllImport("user32.dll")] public static extern bool UnhookWinEvent(IntPtr hook);
    [DllImport("user32.dll")] public static extern bool IsChild(IntPtr parent, IntPtr child);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr hwnd, StringBuilder title, int length);
    [DllImport("user32.dll", SetLastError = true)] public static extern bool GetClientRect(IntPtr hwnd, out Rect rect);
    [DllImport("user32.dll", SetLastError = true)] public static extern bool ClientToScreen(IntPtr hwnd, ref Point point);
    [DllImport("user32.dll", SetLastError = true)] public static extern bool ScreenToClient(IntPtr hwnd, ref Point point);
    [DllImport("user32.dll")] public static extern IntPtr ChildWindowFromPointEx(IntPtr parent, Point point, uint flags);
    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)] public static extern IntPtr SendMessageTimeout(IntPtr hwnd, uint message, UIntPtr wparam, IntPtr lparam, uint flags, uint timeout, out UIntPtr result);
    [DllImport("kernel32.dll")] public static extern void SetLastError(uint value);
    public static readonly IntPtr HwndBottom = new IntPtr(1);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y, int width, int height, uint flags);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [StructLayout(LayoutKind.Sequential)] public struct LastInputInfo { public uint cbSize; public uint dwTime; }
    [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hwnd, uint cmd);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")] public static extern IntPtr GetWindowLongPtr(IntPtr hwnd, int index);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassName(IntPtr hwnd, StringBuilder name, int length);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] public static extern short GetAsyncKeyState(int vKey);
    [DllImport("user32.dll")] public static extern bool GetLastInputInfo(ref LastInputInfo info);
    [DllImport("user32.dll")] public static extern bool SetWindowDisplayAffinity(IntPtr hwnd, uint affinity);
    [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern IntPtr GetKeyboardLayout(uint threadId);
    [DllImport("user32.dll")] public static extern uint MapVirtualKeyEx(uint code, uint type, IntPtr layout);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int ToUnicodeEx(uint key, uint scan, byte[] state, StringBuilder output, int size, uint flags, IntPtr layout);
    public static void Dpi() { try { SetThreadDpiAwarenessContext(new IntPtr(-4)); } catch (EntryPointNotFoundException) { } }
}

public sealed class CursorTheme {
    public string Provider;
    public Color Primary;
    public Color Secondary;
    public object ToStatus() {
        return new {
            provider = Provider,
            primary = new int[] { Primary.R, Primary.G, Primary.B },
            secondary = new int[] { Secondary.R, Secondary.G, Secondary.B }
        };
    }
}

sealed class CursorOverlay : Form {
    public const uint WdaExcludeFromCapture = 0x11;
    public Func<bool> Eligible;
    public IntPtr TargetHwnd;
    public CursorTheme Theme = Engine.DefaultTheme();
    public bool ExcludeFromCaptureApplied { get; private set; }
    Win.Point? position;
    readonly System.Windows.Forms.Timer refresh = new System.Windows.Forms.Timer();
    readonly Win.WinEventProc foregroundChanged;
    IntPtr foregroundHook;
    public CursorOverlay() {
        FormBorderStyle = FormBorderStyle.None; ShowInTaskbar = false; TopMost = false;
        BackColor = Color.Magenta; TransparencyKey = Color.Magenta; Size = new Size(28, 32);
        StartPosition = FormStartPosition.Manual;
        var hiddenHandle = Handle;
        refresh.Interval = 33; refresh.Tick += delegate { RefreshVisibility(); }; refresh.Start();
        foregroundChanged = delegate { RefreshVisibility(); };
        foregroundHook = Win.SetWinEventHook(3, 3, IntPtr.Zero, foregroundChanged, 0, 0, 0);
    }
    protected override void OnHandleCreated(EventArgs e) {
        base.OnHandleCreated(e);
        ExcludeFromCaptureApplied = Win.SetWindowDisplayAffinity(Handle, WdaExcludeFromCapture);
    }
    public void SetTheme(CursorTheme theme) {
        Theme = theme ?? Engine.DefaultTheme();
        if (IsHandleCreated && !IsDisposed) Invalidate();
    }
    public static bool IsTopMostWindow(IntPtr hwnd) {
        return hwnd != IntPtr.Zero && Win.IsWindow(hwnd) && (Win.GetWindowLongPtr(hwnd, -20).ToInt64() & 0x8L) != 0;
    }
    public static IntPtr ResolveOverlayInsertAfter(IntPtr targetHwnd, IntPtr overlayHandle) {
        if (targetHwnd == IntPtr.Zero || !Win.IsWindow(targetHwnd)) return IntPtr.Zero;
        bool targetTopmost = IsTopMostWindow(targetHwnd);
        IntPtr prev = Win.GetWindow(targetHwnd, 3); // GW_HWNDPREV
        int guard = 0;
        while (prev == overlayHandle && guard++ < 8) prev = Win.GetWindow(prev, 3);
        if (prev != IntPtr.Zero) {
            if (!targetTopmost && IsTopMostWindow(prev)) return IntPtr.Zero;
            return prev;
        }
        return targetTopmost ? new IntPtr(-1) : IntPtr.Zero;
    }
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get { var p = base.CreateParams; p.ExStyle |= 0x08000000 | 0x00000080 | 0x00000020 | 0x00080000; return p; }
    }
    protected override void WndProc(ref Message m) {
        if (m.Msg == 0x84) { m.Result = new IntPtr(-1); return; }
        if (m.Msg == 0x21) { m.Result = new IntPtr(3); return; }
        base.WndProc(ref m);
    }
    protected override void OnPaint(PaintEventArgs e) {
        var polygon = new Point[] { new Point(1, 1), new Point(1, 25), new Point(8, 19), new Point(13, 30), new Point(18, 28), new Point(13, 17), new Point(24, 17) };
        var theme = Theme ?? Engine.DefaultTheme();
        using (var brush = new LinearGradientBrush(new Point(1, 1), new Point(24, 30), theme.Primary, theme.Secondary)) {
            e.Graphics.FillPolygon(brush, polygon);
        }
        e.Graphics.DrawPolygon(Pens.Black, polygon);
    }
    public void Place(Win.Point p) {
        position = p; RefreshVisibility();
    }
    public void RefreshVisibility() {
        if (IsDisposed || Disposing) return;
        bool allowed = false;
        try { allowed = position.HasValue && Eligible != null && Eligible(); } catch { }
        if (!allowed) { if (Visible) Hide(); return; }
        var p = position.Value;
        Location = new Point(p.X, p.Y);
        if (!Eligible()) { if (Visible) Hide(); return; }
        if (!Visible) Show();
        if (!Eligible()) { Hide(); return; }
        IntPtr insertAfter = ResolveOverlayInsertAfter(TargetHwnd, Handle);
        Win.SetWindowPos(Handle, insertAfter, p.X, p.Y, Width, Height, 0x0010);
        // Foreground can change between validation and ShowWindow; recheck promptly.
        if (!Eligible()) { Hide(); return; }
        Invalidate();
    }
    protected override void Dispose(bool disposing) {
        if (disposing) {
            refresh.Stop(); refresh.Dispose();
            if (foregroundHook != IntPtr.Zero) { Win.UnhookWinEvent(foregroundHook); foregroundHook = IntPtr.Zero; }
        }
        base.Dispose(disposing);
    }
}

sealed class Lease {
    public string Id;
    public IntPtr Root, Captured;
    public uint Pid;
    public long StartTicks;
    public uint Buttons;
    public Win.Point? Position;
    public CursorOverlay Overlay;
    public IntPtr KeyboardTarget;
    public TargetAttachment Attachment;
    public readonly Dictionary<int, IntPtr> HeldKeys = new Dictionary<int, IntPtr>();
    public readonly byte[] KeyToggles = new byte[256];
    // Set by the stdin reader thread; everything else is UI-thread only.
    public volatile bool PauseRequested;
    public bool Paused, PauseFailed, WasAttached, UserInspecting;
    public int Epoch;
    public object RawFilterRestoration;
}

public sealed class PauseCancelledException : InvalidOperationException {
    public PauseCancelledException(string message) : base(message) { }
}

public sealed class Engine : IDisposable {
    const uint EventSystemForeground = 0x0003u;
    const uint EventObjectShow = 0x8002u;
    const uint WinEventOutOfContext = 0x0000u;
    const uint WinEventSkipOwnProcess = 0x0002u;
    const uint SwpBottomFlags = 0x0001u | 0x0002u | 0x0010u | 0x0400u;
    public IntPtr OwnerWindow;
    readonly ConcurrentDictionary<string, Lease> leases = new ConcurrentDictionary<string, Lease>();
    IntPtr foregroundHook;
    IntPtr showHook;
    Win.WinEventProc winEventProc;
    IntPtr lastUserFg;
    string lastRawFgClass = "";
    bool enforcingZOrder;
    public Engine() { SeedLastUserForeground(); }
    static string WindowClass(IntPtr hwnd) {
        if (hwnd == IntPtr.Zero || !Win.IsWindow(hwnd)) return "";
        var sb = new StringBuilder(128);
        return Win.GetClassName(hwnd, sb, sb.Capacity) > 0 ? sb.ToString() : "";
    }
    internal static bool IsOwnedBy(IntPtr hwnd, IntPtr root) {
        if (hwnd == IntPtr.Zero || root == IntPtr.Zero || hwnd == root) return false;
        IntPtr cur = hwnd;
        for (int i = 0; i < 8 && cur != IntPtr.Zero; i++) {
            cur = Win.GetWindow(cur, 4); // GW_OWNER
            if (cur == root) return true;
        }
        return false;
    }
    internal static bool IsShellSwitcherClass(string cls) {
        if (String.IsNullOrEmpty(cls)) return false;
        return cls == "Shell_TrayWnd" || cls == "Shell_SecondaryTrayWnd"
            || cls == "TaskListThumbnailWnd" || cls == "XamlExplorerHostIslandWindow"
            || cls == "ForegroundStaging" || cls == "MultitaskingViewFrame"
            || cls == "TaskSwitcherWnd" || cls == "NotifyIconOverflowWindow"
            || cls == "#32768";
    }
    internal static bool IsOwnWindow(IntPtr hwnd, uint hwndPid, uint ownPid, IntPtr ownerWindow, IEnumerable<Lease> activeLeases) {
        if (hwnd == IntPtr.Zero) return false;
        if (ownPid != 0 && hwndPid == ownPid) return true;
        if (ownerWindow != IntPtr.Zero && hwnd == ownerWindow) return true;
        if (activeLeases != null) {
            foreach (var lease in activeLeases) {
                if (lease != null && lease.Overlay != null && lease.Overlay.IsHandleCreated && hwnd == lease.Overlay.Handle) return true;
            }
        }
        return false;
    }
    static bool MatchesLeaseWindow(Lease lease, IntPtr hwnd) {
        if (lease == null || hwnd == IntPtr.Zero || lease.Root == IntPtr.Zero) return false;
        return hwnd == lease.Root || IsOwnedBy(hwnd, lease.Root);
    }
    static bool IsTargetWindow(IEnumerable<Lease> activeLeases, IntPtr hwnd, uint hwndPid, bool includePaused, bool includeInspecting = true) {
        if (hwnd == IntPtr.Zero || activeLeases == null) return false;
        foreach (var lease in activeLeases) {
            if (lease == null || (!includePaused && lease.Paused) || (!includeInspecting && lease.UserInspecting)) continue;
            if (MatchesLeaseWindow(lease, hwnd)) return true;
        }
        return false;
    }
    internal static bool ShouldPushTargetTopLevel(IEnumerable<Lease> activeLeases, IntPtr hwnd, uint hwndPid, bool isTopLevel) {
        if (!isTopLevel) return false;
        return IsTargetWindow(activeLeases, hwnd, hwndPid, false, false);
    }
    internal static bool IsTargetForegroundWindow(IEnumerable<Lease> activeLeases, IntPtr fgHwnd, uint fgPid) {
        return IsTargetWindow(activeLeases, fgHwnd, fgPid, false, false);
    }
    internal static bool IsValidUserForeground(IEnumerable<Lease> activeLeases, IntPtr hwnd, uint hwndPid, uint ownPid, IntPtr ownerWindow, bool isTopLevel, bool isVisible, bool isMinimized) {
        if (hwnd == IntPtr.Zero || !isTopLevel || !isVisible || isMinimized) return false;
        if (IsOwnWindow(hwnd, hwndPid, ownPid, ownerWindow, activeLeases)) return false;
        if (IsTargetWindow(activeLeases, hwnd, hwndPid, true, true)) return false;
        return true;
    }
    internal static bool ShouldTrackUserForeground(IEnumerable<Lease> activeLeases, IntPtr hwnd, uint hwndPid, uint ownPid, IntPtr ownerWindow, bool isTopLevel, bool isVisible, bool isMinimized) {
        return IsValidUserForeground(activeLeases, hwnd, hwndPid, ownPid, ownerWindow, isTopLevel, isVisible, isMinimized);
    }
    static bool IsUserInspectActivation(IntPtr targetHwnd, string prevFgClass) {
        var lii = new Win.LastInputInfo { cbSize = (uint)Marshal.SizeOf(typeof(Win.LastInputInfo)) };
        if (!Win.GetLastInputInfo(ref lii)) return false;
        uint elapsedMs = unchecked((uint)Environment.TickCount - lii.dwTime);
        if (elapsedMs > 700u) return false;
        if (IsShellSwitcherClass(prevFgClass)) return true;
        if ((Win.GetAsyncKeyState(0x12) & 0x8000) != 0 || (Win.GetAsyncKeyState(0x5B) & 0x8000) != 0 || (Win.GetAsyncKeyState(0x5C) & 0x8000) != 0) return true;
        Win.Point pt;
        if (Win.GetCursorPos(out pt)) {
            IntPtr under = Win.WindowFromPoint(pt);
            if (under != IntPtr.Zero) {
                IntPtr rootUnder = Win.GetAncestor(under, 2);
                if (IsShellSwitcherClass(WindowClass(rootUnder))) return true;
                bool mouseDown = (Win.GetAsyncKeyState(0x01) & 0x8000) != 0
                    || (Win.GetAsyncKeyState(0x02) & 0x8000) != 0
                    || (Win.GetAsyncKeyState(0x04) & 0x8000) != 0;
                if (mouseDown && rootUnder == targetHwnd) return true;
            }
        }
        return false;
    }
    internal static bool IsWindowAbove(IntPtr candidate, IntPtr reference) {
        if (candidate == IntPtr.Zero || reference == IntPtr.Zero || candidate == reference) return false;
        IntPtr cur = Win.GetWindow(reference, 3); // GW_HWNDPREV
        for (int steps = 0; cur != IntPtr.Zero && steps < 2048; steps++) {
            if (cur == candidate) return true;
            cur = Win.GetWindow(cur, 3);
        }
        return false;
    }
    static uint GetWindowPid(IntPtr hwnd) { uint pid; Win.GetWindowThreadProcessId(hwnd, out pid); return pid; }
    bool MatchesValidUserForeground(IntPtr hwnd, IEnumerable<Lease> snapshot, bool requireUnownedNonTool) {
        if (hwnd == IntPtr.Zero || !Win.IsWindow(hwnd)) return false;
        uint pid = GetWindowPid(hwnd);
        uint ownPid = (uint)Process.GetCurrentProcess().Id;
        bool top = Win.GetAncestor(hwnd, 2) == hwnd;
        if (!IsValidUserForeground(snapshot, hwnd, pid, ownPid, OwnerWindow, top, Win.IsWindowVisible(hwnd), Win.IsIconic(hwnd))) return false;
        if (requireUnownedNonTool) {
            if (Win.GetWindow(hwnd, 4) != IntPtr.Zero) return false;
            long exStyle = Win.GetWindowLongPtr(hwnd, -20).ToInt64();
            if ((exStyle & 0x00000080L) != 0) return false;
        }
        return true;
    }
    void SeedLastUserForeground() {
        IntPtr fg = Win.GetForegroundWindow();
        if (MatchesValidUserForeground(fg, leases.Values, false)) lastUserFg = fg;
    }
    IntPtr FindFallbackUserForeground(IEnumerable<Lease> snapshot) {
        IntPtr found = IntPtr.Zero;
        Win.EnumWindows(delegate(IntPtr hwnd, IntPtr data) {
            if (MatchesValidUserForeground(hwnd, snapshot, true)) { found = hwnd; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }
    static void PushToBottom(IntPtr hwnd) {
        if (hwnd != IntPtr.Zero && Win.IsWindow(hwnd) && Win.GetAncestor(hwnd, 2) == hwnd && !Win.IsIconic(hwnd)) {
            Win.SetWindowPos(hwnd, Win.HwndBottom, 0, 0, 0, 0, SwpBottomFlags);
        }
    }
    void RestoreUserForeground(IntPtr fg, IEnumerable<Lease> snapshot) {
        IntPtr restore = lastUserFg;
        if (!MatchesValidUserForeground(restore, snapshot, false)) {
            restore = FindFallbackUserForeground(snapshot);
            if (restore != IntPtr.Zero) lastUserFg = restore;
        }
        if (restore == IntPtr.Zero) return;
        uint fgPid; uint fgTid = Win.GetWindowThreadProcessId(fg, out fgPid);
        uint userPid; uint userTid = Win.GetWindowThreadProcessId(restore, out userPid);
        uint curTid = Win.GetCurrentThreadId();
        bool attachedFg = false, attachedUser = false;
        try {
            if (fgTid != 0 && fgTid != curTid) attachedFg = Win.AttachThreadInput(curTid, fgTid, true);
            if (userTid != 0 && userTid != curTid && userTid != fgTid) attachedUser = Win.AttachThreadInput(curTid, userTid, true);
            Win.SetForegroundWindow(restore);
        } finally {
            if (attachedUser) Win.AttachThreadInput(curTid, userTid, false);
            if (attachedFg) Win.AttachThreadInput(curTid, fgTid, false);
        }
        PushToBottom(fg);
    }
    void EnforceTargetBackground(IntPtr targetHwnd) {
        if (enforcingZOrder) return;
        enforcingZOrder = true;
        try {
            var snapshot = new List<Lease>(leases.Values);
            IntPtr fg = Win.GetForegroundWindow();
            uint fgPid = fg != IntPtr.Zero ? GetWindowPid(fg) : 0;
            uint ownPid = (uint)Process.GetCurrentProcess().Id;
            if (fg != IntPtr.Zero && !IsShellSwitcherClass(WindowClass(fg))
                && ShouldTrackUserForeground(snapshot, fg, fgPid, ownPid, OwnerWindow, Win.GetAncestor(fg, 2) == fg, Win.IsWindowVisible(fg), Win.IsIconic(fg))) {
                lastUserFg = fg;
            }
            uint targetPid = (targetHwnd != IntPtr.Zero && Win.IsWindow(targetHwnd)) ? GetWindowPid(targetHwnd) : 0;
            if (targetHwnd != IntPtr.Zero && ShouldPushTargetTopLevel(snapshot, targetHwnd, targetPid, Win.GetAncestor(targetHwnd, 2) == targetHwnd)) {
                PushToBottom(targetHwnd);
            }
            foreach (var lease in snapshot) {
                if (lease == null || lease.Paused || lease.UserInspecting || lease.Root == IntPtr.Zero) continue;
                if (targetHwnd == IntPtr.Zero || lease.Root == targetHwnd || IsOwnedBy(targetHwnd, lease.Root)) {
                    PushToBottom(lease.Root);
                }
            }
            if (fg != IntPtr.Zero && IsTargetForegroundWindow(snapshot, fg, fgPid)) {
                RestoreUserForeground(fg, snapshot);
            }
        } finally {
            enforcingZOrder = false;
        }
    }
    void OnWinEvent(IntPtr hook, uint evt, IntPtr hwnd, int objId, int childId, uint thread, uint time) {
        if (enforcingZOrder || hwnd == IntPtr.Zero || objId != 0 || childId != 0) return;
        if (!Win.IsWindow(hwnd) || Win.GetAncestor(hwnd, 2) != hwnd) return;
        if (evt == EventSystemForeground) {
            string prevClass = lastRawFgClass;
            string curClass = WindowClass(hwnd);
            lastRawFgClass = curClass;
            var snapshot = new List<Lease>(leases.Values);
            uint pid = GetWindowPid(hwnd);
            uint ownPid = (uint)Process.GetCurrentProcess().Id;
            if (IsShellSwitcherClass(curClass)) return;
            bool matchedTarget = false;
            foreach (var lease in snapshot) {
                if (lease != null && !lease.Paused && MatchesLeaseWindow(lease, hwnd)) {
                    matchedTarget = true;
                    break;
                }
            }
            if (matchedTarget) {
                if (IsUserInspectActivation(hwnd, prevClass)) {
                    foreach (var lease in snapshot) {
                        if (lease != null && !lease.Paused && MatchesLeaseWindow(lease, hwnd)) lease.UserInspecting = true;
                    }
                    return;
                }
                EnforceTargetBackground(hwnd);
                return;
            }
            if (ShouldTrackUserForeground(snapshot, hwnd, pid, ownPid, OwnerWindow, true, Win.IsWindowVisible(hwnd), Win.IsIconic(hwnd))) {
                lastUserFg = hwnd;
                enforcingZOrder = true;
                try {
                    foreach (var lease in snapshot) {
                        if (lease != null && lease.UserInspecting) {
                            lease.UserInspecting = false;
                            if (!lease.Paused && lease.Root != IntPtr.Zero) {
                                PushToBottom(lease.Root);
                                var att = lease.Attachment;
                                if (att != null) {
                                    var target = lease.KeyboardTarget != IntPtr.Zero && Win.IsWindow(lease.KeyboardTarget) ? lease.KeyboardTarget : lease.Root;
                                    try { att.Send(5, 3, new Win.Point(), lease.Buttons, target, 0, 0, 0, 0, 0); } catch { }
                                }
                            }
                        }
                    }
                } finally {
                    enforcingZOrder = false;
                }
                return;
            }
            if (ShouldPushTargetTopLevel(snapshot, hwnd, pid, true)) EnforceTargetBackground(hwnd);
            return;
        }
        if (evt == EventObjectShow) {
            uint pid = GetWindowPid(hwnd);
            if (ShouldPushTargetTopLevel(leases.Values, hwnd, pid, true)) EnforceTargetBackground(hwnd);
        }
    }
    void EnsureZOrderWatcher() {
        if (winEventProc == null) winEventProc = new Win.WinEventProc(OnWinEvent);
        if (foregroundHook == IntPtr.Zero) foregroundHook = Win.SetWinEventHook(EventSystemForeground, EventSystemForeground, IntPtr.Zero, winEventProc, 0, 0, WinEventOutOfContext | WinEventSkipOwnProcess);
        if (showHook == IntPtr.Zero) showHook = Win.SetWinEventHook(EventObjectShow, EventObjectShow, IntPtr.Zero, winEventProc, 0, 0, WinEventOutOfContext | WinEventSkipOwnProcess);
    }
    void StopZOrderWatcher() {
        if (foregroundHook != IntPtr.Zero) { Win.UnhookWinEvent(foregroundHook); foregroundHook = IntPtr.Zero; }
        if (showHook != IntPtr.Zero) { Win.UnhookWinEvent(showHook); showHook = IntPtr.Zero; }
    }
    public void Dispose() { StopZOrderWatcher(); }
    public static Dictionary<string, object> Obj(object value) {
        var result = value as Dictionary<string, object>;
        if (result == null) throw new ArgumentException("Expected JSON object"); return result;
    }
    static object Required(Dictionary<string, object> args, string name) {
        object value; if (!args.TryGetValue(name, out value)) throw new ArgumentException("Missing " + name); return value;
    }
    public static int Integer(object value, int low, int high, string name) {
        if (!(value is int) && !(value is long)) throw new ArgumentException("Invalid integer " + name);
        long number = Convert.ToInt64(value);
        if (number < low || number > high) throw new ArgumentException("Out of range " + name); return (int)number;
    }
    public static Win.Point Point(object value) {
        var args = Obj(value);
        return new Win.Point { X = Integer(Required(args, "x"), -32767, 32767, "x"), Y = Integer(Required(args, "y"), -32767, 32767, "y") };
    }
    static IntPtr Hwnd(object value) {
        long handle;
        if (!(value is string) || !Int64.TryParse((string)value, out handle) || handle <= 0) throw new ArgumentException("Invalid target HWND string");
        return new IntPtr(handle);
    }
    static string Text(Dictionary<string, object> args, string key, string fallback) { object value; if (!args.TryGetValue(key, out value)) return fallback; if (!(value is string)) throw new ArgumentException("Invalid " + key); return (string)value; }
    static long Start(uint pid) { using (var process = Process.GetProcessById((int)pid)) return process.StartTime.ToUniversalTime().Ticks; }
    static object Bounds(IntPtr root) {
        Win.Rect r; var p = new Win.Point();
        if (!Win.GetClientRect(root, out r) || !Win.ClientToScreen(root, ref p)) throw new InvalidOperationException("Cannot read target client bounds");
        return new { x = p.X, y = p.Y, width = r.Right - r.Left, height = r.Bottom - r.Top };
    }
    static object Describe(IntPtr root) {
        uint pid; Win.GetWindowThreadProcessId(root, out pid);
        var title = new StringBuilder(512); Win.GetWindowText(root, title, title.Capacity);
        return new { hwnd = root.ToInt64().ToString(), pid = pid, title = title.ToString(), clientBounds = Bounds(root) };
    }
    static void Validate(Lease lease) {
        uint pid;
        if (!Win.IsWindow(lease.Root) || Win.GetAncestor(lease.Root, 2) != lease.Root || Win.GetWindowThreadProcessId(lease.Root, out pid) == 0 || pid != lease.Pid || Start(pid) != lease.StartTicks) throw new InvalidOperationException("Target closed or HWND/PID identity changed; input blocked");
        if (!Win.IsWindowVisible(lease.Root) || Win.IsIconic(lease.Root)) throw new InvalidOperationException("Target must be visible and not minimized");
    }
    Lease Owned(Dictionary<string, object> args, bool validate) {
        string id = Text(args, "session", ""); Lease lease;
        if (!leases.TryGetValue(id, out lease)) throw new InvalidOperationException("Unknown owned session lease");
        if (validate) Validate(lease); return lease;
    }
    public void SignalPause(string id) {
        Lease lease;
        if (leases.TryGetValue(id, out lease)) { lease.PauseRequested = true; var attachment = lease.Attachment; if (attachment != null) attachment.CancelRawFilter(); }
    }
    static void Checkpoint(Lease lease) {
        if (lease.PauseRequested || lease.Paused) throw new PauseCancelledException("Action cancelled by pause; partial outcome; no automatic retry");
    }
    // winhands draws one agent cursor for every route (UIA, native, posted) from Python; the host's own cursor
    // would be a second one on coordinate input. WINHANDS_NATIVE_CURSOR=1 brings it back.
    static readonly bool NativeCursor = Environment.GetEnvironmentVariable("WINHANDS_NATIVE_CURSOR") == "1";
    static bool CursorEligible(Lease lease) {
        if (!NativeCursor) return false;
        // Shown whenever the target itself is on screen, foreground or not: the overlay sits right above the target
        // in Z-order (never topmost), so windows over the target still cover it. Hidden while paused or minimized.
        if (lease.Paused || lease.PauseRequested) return false;
        if (!lease.Position.HasValue || !Win.IsWindowVisible(lease.Root) || Win.IsIconic(lease.Root)) return false;
        try { Inside(lease, lease.Position.Value); return true; } catch { return false; }
    }
    public static CursorTheme DefaultTheme() {
        return new CursorTheme { Provider = "claude", Primary = Color.FromArgb(255, 140, 60), Secondary = Color.FromArgb(217, 119, 87) };
    }
    static Color ParseColorStop(object value, string name) {
        var list = value as System.Collections.IList;
        if (list != null) {
            if (list.Count != 3) throw new ArgumentException("RGB array " + name + " must have 3 channels");
            return Color.FromArgb(Integer(list[0], 0, 255, name + "[0]"), Integer(list[1], 0, 255, name + "[1]"), Integer(list[2], 0, 255, name + "[2]"));
        }
        var map = value as Dictionary<string, object>;
        if (map != null) {
            return Color.FromArgb(Integer(Required(map, "r"), 0, 255, name + ".r"), Integer(Required(map, "g"), 0, 255, name + ".g"), Integer(Required(map, "b"), 0, 255, name + ".b"));
        }
        var hex = value as string;
        if (hex != null) {
            string clean = hex.StartsWith("#") ? hex.Substring(1) : hex;
            if (clean.Length == 6) {
                try {
                    return Color.FromArgb(Convert.ToInt32(clean.Substring(0, 2), 16), Convert.ToInt32(clean.Substring(2, 2), 16), Convert.ToInt32(clean.Substring(4, 2), 16));
                } catch { }
            }
        }
        throw new ArgumentException("Invalid RGB color stop for " + name);
    }
    public static CursorTheme ResolveTheme(Dictionary<string, object> args, CursorTheme current = null) {
        var theme = current != null
            ? new CursorTheme { Provider = current.Provider, Primary = current.Primary, Secondary = current.Secondary }
            : DefaultTheme();
        if (args.ContainsKey("provider")) {
            string provider = Text(args, "provider", "").Trim().ToLowerInvariant();
            if (provider == "claude" || provider == "claude-code" || provider == "anthropic") {
                theme.Provider = "claude"; theme.Primary = Color.FromArgb(255, 140, 60); theme.Secondary = Color.FromArgb(217, 119, 87);
            } else if (provider == "antigravity" || provider == "agy" || provider == "gemini" || provider == "google") {
                theme.Provider = "antigravity"; theme.Primary = Color.FromArgb(96, 165, 250); theme.Secondary = Color.FromArgb(37, 99, 235);
            } else if (provider == "codex" || provider == "codex-cli" || provider == "openai" || provider == "chatgpt") {
                theme.Provider = "codex"; theme.Primary = Color.FromArgb(205, 205, 212); theme.Secondary = Color.FromArgb(112, 112, 122);
            } else if (provider == "custom" && (args.ContainsKey("primary") || args.ContainsKey("secondary"))) {
                theme.Provider = "custom";
            } else {
                throw new ArgumentException("Unknown cursor provider: " + provider);
            }
        }
        if (args.ContainsKey("primary")) {
            theme.Primary = ParseColorStop(args["primary"], "primary");
            if (!args.ContainsKey("secondary") && !args.ContainsKey("provider")) theme.Secondary = theme.Primary;
        }
        if (args.ContainsKey("secondary")) theme.Secondary = ParseColorStop(args["secondary"], "secondary");
        return theme;
    }
    static string PhysicalFilterLabel(object restoration, bool wasAttached) {
        if (restoration == null) return wasAttached ? "disarmed" : "none";
        try {
            var json = new JavaScriptSerializer();
            var map = Obj(json.DeserializeObject(json.Serialize(restoration)));
            object rawState;
            if (map.TryGetValue("physicalFilter", out rawState) && rawState is string) {
                string label = (string)rawState;
                return label == "disabled" ? "disarmed" : label;
            }
        } catch { }
        return wasAttached ? "disarmed" : "none";
    }
    static object InputStatus(Lease lease) {
        lease.Overlay.RefreshVisibility();
        var json = new JavaScriptSerializer();
        object native = lease.Attachment == null ? (object)new { active = false } : lease.Attachment.Status();
        var status = Obj(json.DeserializeObject(json.Serialize(native)));
        status["cursorPolicy"] = "target-visible";
        status["cursorVisible"] = lease.Overlay.IsHandleCreated && Win.IsWindowVisible(lease.Overlay.Handle);
        status["virtualPosition"] = lease.Position.HasValue ? (object)new { x = lease.Position.Value.X, y = lease.Position.Value.Y } : null;
        status["overlayHwnd"] = lease.Overlay.IsHandleCreated ? lease.Overlay.Handle.ToInt64().ToString() : null;
        status["excludeFromCapture"] = lease.Overlay.ExcludeFromCaptureApplied;
        status["cursorTheme"] = (lease.Overlay.Theme ?? DefaultTheme()).ToStatus();
        status["paused"] = lease.Paused; status["pauseRequested"] = lease.PauseRequested; status["pauseFailed"] = lease.PauseFailed; status["pauseEpoch"] = lease.Epoch;
        if (lease.Attachment == null) {
            if (lease.RawFilterRestoration != null) status["rawPhysicalFilter"] = lease.RawFilterRestoration;
            status["physicalFilter"] = PhysicalFilterLabel(lease.RawFilterRestoration, lease.WasAttached);
        } else if (status.ContainsKey("rawPhysicalFilter")) {
            var rf = status["rawPhysicalFilter"] as Dictionary<string, object>;
            if (rf != null && rf.ContainsKey("physicalFilter")) status["physicalFilter"] = rf["physicalFilter"];
        }
        return status;
    }
    static bool IsInTargetTree(Lease lease, IntPtr hwnd) {
        if (hwnd == IntPtr.Zero || lease.Root == IntPtr.Zero) return false;
        if (hwnd == lease.Root || Win.IsChild(lease.Root, hwnd)) return true;
        uint pid;
        if (Win.GetWindowThreadProcessId(hwnd, out pid) == 0 || pid != lease.Pid) return false;
        IntPtr top = Win.GetAncestor(hwnd, 2);
        return top != IntPtr.Zero && IsOwnedBy(top, lease.Root);
    }
    static bool PointInClient(IntPtr hwnd, Win.Point p) {
        var local = p; Win.Rect r;
        return Win.ScreenToClient(hwnd, ref local) && Win.GetClientRect(hwnd, out r)
            && local.X >= r.Left && local.Y >= r.Top && local.X < r.Right && local.Y < r.Bottom;
    }
    static IntPtr FindOwnedPopupAt(Lease lease, Win.Point p) {
        IntPtr found = IntPtr.Zero;
        Win.EnumWindows(delegate(IntPtr hwnd, IntPtr data) {
            if (hwnd == lease.Root || !Win.IsWindowVisible(hwnd) || Win.IsIconic(hwnd)) return true;
            uint pid;
            if (Win.GetWindowThreadProcessId(hwnd, out pid) == 0 || pid != lease.Pid) return true;
            if (!IsOwnedBy(hwnd, lease.Root)) return true;
            if (PointInClient(hwnd, p)) { found = hwnd; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }
    static void Inside(Lease lease, Win.Point p) {
        Validate(lease);
        if (!PointInClient(lease.Root, p) && FindOwnedPopupAt(lease, p) == IntPtr.Zero)
            throw new ArgumentException("Coordinate outside pinned target client bounds");
    }
    static IntPtr Recipient(Lease lease, Win.Point p) {
        if (lease.Buttons != 0 && lease.Captured != IntPtr.Zero) {
            uint pid; Win.GetWindowThreadProcessId(lease.Captured, out pid);
            if (!Win.IsWindow(lease.Captured) || pid != lease.Pid || !IsInTargetTree(lease, lease.Captured)) throw new InvalidOperationException("Captured target child closed or changed");
            return lease.Captured;
        }
        IntPtr current = FindOwnedPopupAt(lease, p);
        if (current == IntPtr.Zero) current = lease.Root;
        for (int depth = 0; depth < 32; depth++) {
            var local = p;
            if (!Win.ScreenToClient(current, ref local)) throw new InvalidOperationException("Cannot map target child coordinates");
            var child = Win.ChildWindowFromPointEx(current, local, 1 | 2 | 4);
            if (child == IntPtr.Zero || child == current) return current;
            uint pid; Win.GetWindowThreadProcessId(child, out pid);
            if (pid != lease.Pid || !IsInTargetTree(lease, child)) throw new InvalidOperationException("Target child ownership mismatch");
            current = child;
        }
        throw new InvalidOperationException("Target child nesting exceeds limit");
    }
    static IntPtr Pack(Win.Point p) { return new IntPtr(unchecked((int)((uint)(p.X & 0xffff) | ((uint)(p.Y & 0xffff) << 16)))); }
    static void ValidateRecipient(Lease lease, IntPtr child) {
        Validate(lease);
        uint pid; Win.GetWindowThreadProcessId(child, out pid);
        if (!Win.IsWindow(child) || pid != lease.Pid || !IsInTargetTree(lease, child)) throw new InvalidOperationException("Recipient HWND changed");
    }
    void SendRaw(Lease lease, IntPtr child, uint message, uint wparam, IntPtr lparam) {
        ValidateRecipient(lease, child);
        UIntPtr result; Win.SetLastError(0);
        if (Win.SendMessageTimeout(child, message, new UIntPtr(wparam), lparam, 0x0001 | 0x0002 | 0x0020, 250, out result) == IntPtr.Zero) throw new InvalidOperationException("Target message failed/timed out (Win32 " + Marshal.GetLastWin32Error() + "); outcome unknown; no automatic retry");
    }
    void Send(Lease lease, IntPtr child, uint message, uint flags, Win.Point p, bool screen) {
        if (lease.Attachment != null) {
            ValidateRecipient(lease, child);
            lease.Attachment.Send(9, flags, p, lease.Buttons, child, 0, 0, 0, 0, message);
            return;
        }
        var local = p;
        if (!screen && !Win.ScreenToClient(child, ref local)) throw new InvalidOperationException("Cannot map recipient coordinates");
        SendRaw(lease, child, message, flags, Pack(local));
    }
    void EnforceIfForeground(Lease lease) {
        if (lease.Paused || lease.PauseRequested || lease.UserInspecting) return;
        IntPtr fg = Win.GetForegroundWindow();
        if (fg == lease.Root || IsOwnedBy(fg, lease.Root)
            || (lastUserFg != IntPtr.Zero && Win.IsWindow(lastUserFg) && IsWindowAbove(lease.Root, lastUserFg))) {
            EnforceTargetBackground(lease.Root);
        }
    }
    void Move(Lease lease, Win.Point p) {
        Inside(lease, p); var child = Recipient(lease, p);
        if (!Virtual(lease, 1, 0, p, lease.Buttons, child, 0, 0, 0, 0, 0)) Send(lease, child, 0x0200, lease.Buttons, p, false);
        lease.Position = p; lease.Overlay.Place(p); Application.DoEvents();
        EnforceIfForeground(lease);
    }
    public static uint ButtonMask(string button) {
        if (button == "left") return 1; if (button == "right") return 2; if (button == "middle") return 16;
        throw new ArgumentException("Invalid button");
    }
    void Button(Lease lease, string button, string action) {
        uint bit = ButtonMask(button);
        if (!lease.Position.HasValue) throw new InvalidOperationException("Move cursor inside target before clicking");
        if (action != "down" && action != "up") throw new ArgumentException("Invalid button action");
        var p = lease.Position.Value; Inside(lease, p); var child = Recipient(lease, p);
        uint message = button == "left" ? 0x0201u : button == "right" ? 0x0204u : 0x0207u;
        if (action == "up") message++;
        uint prior = lease.Buttons, next = action == "down" ? prior | bit : prior & ~bit;
        if (action == "down") { lease.Buttons = next; lease.Captured = child; lease.KeyboardTarget = child; }
        if (!Virtual(lease, 2, action == "up" ? 1u : 0, p, next, child, bit, 0, 0, 0, message)) Send(lease, child, message, next, p, false);
        lease.Buttons = next;
        if (next == 0) lease.Captured = IntPtr.Zero;
        EnforceIfForeground(lease);
    }
    public static Win.Point Eased(Win.Point from, Win.Point to, int index, int ticks) {
        double t = (double)index / ticks, e = 1 - Math.Pow(1 - t, 3);
        return new Win.Point { X = (int)Math.Floor(from.X + (to.X - from.X) * e + 0.5), Y = (int)Math.Floor(from.Y + (to.Y - from.Y) * e + 0.5) };
    }
    object Smooth(Lease lease, Win.Point from, Win.Point to, int ticks) {
        Inside(lease, from); Inside(lease, to);
        var clock = Stopwatch.StartNew(); var times = new List<double>();
        for (int i = 1; i <= ticks; i++) {
            Checkpoint(lease);
            double deadline = i * 1000.0 / 60;
            while (clock.Elapsed.TotalMilliseconds < deadline) {
                double remaining = deadline - clock.Elapsed.TotalMilliseconds;
                if (remaining > 2) Thread.Sleep((int)remaining - 1); else Thread.SpinWait(100);
            }
            Move(lease, Eased(from, to, i, ticks)); times.Add(clock.Elapsed.TotalMilliseconds);
        }
        double elapsed = clock.Elapsed.TotalMilliseconds;
        return new { dispatchedTicks = ticks, nominalHz = 60, elapsedMs = elapsed, observedHz = ticks * 1000 / elapsed, dispatchTimesMs = times, position = new { x = to.X, y = to.Y } };
    }
    void Tap(Lease lease, string button) {
        Exception failure = null;
        try { Button(lease, button, "down"); Thread.Sleep(30); }
        catch (Exception error) { failure = error; throw; }
        finally {
            try { Button(lease, button, "up"); }
            catch (Exception error) { throw new InvalidOperationException("Tap release failed: " + (failure == null ? "" : failure.Message) + "; " + error.Message); }
        }
    }
    static IntPtr ResolveDefaultKeyboardTarget(Lease lease) {
        try {
            if (lease.Position.HasValue) {
                Win.Rect r; var local = lease.Position.Value;
                if (Win.ScreenToClient(lease.Root, ref local) && Win.GetClientRect(lease.Root, out r)
                    && local.X >= r.Left && local.Y >= r.Top && local.X < r.Right && local.Y < r.Bottom) {
                    var underCursor = Recipient(lease, lease.Position.Value);
                    if (underCursor != IntPtr.Zero) return underCursor;
                }
            }
            Win.Rect client; var origin = new Win.Point();
            if (Win.GetClientRect(lease.Root, out client) && Win.ClientToScreen(lease.Root, ref origin)
                && client.Right > client.Left && client.Bottom > client.Top) {
                var center = new Win.Point { X = origin.X + (client.Right - client.Left) / 2, Y = origin.Y + (client.Bottom - client.Top) / 2 };
                var atCenter = Recipient(lease, center);
                if (atCenter != IntPtr.Zero) return atCenter;
            }
        } catch { }
        return lease.Root;
    }
    static IntPtr KeyboardRecipient(Lease lease, Dictionary<string, object> args) {
        if (args.ContainsKey("childHwnd")) {
            var explicitChild = Hwnd(args["childHwnd"]);
            ValidateRecipient(lease, explicitChild);
            return explicitChild;
        }
        var child = lease.KeyboardTarget;
        if (child == IntPtr.Zero) {
            child = ResolveDefaultKeyboardTarget(lease);
            lease.KeyboardTarget = child;
        }
        ValidateRecipient(lease, child);
        return child;
    }
    public static bool IsExtendedVkey(int vkey) {
        // MapVirtualKeyEx(MAPVK_VK_TO_VSC_EX) drops the 0xE0 prefix on Windows for navigation/editing keys
        // (turning ArrowDown into Numpad2 in Chromium). Mark inherently extended virtual keys explicitly.
        return (vkey >= 0x21 && vkey <= 0x28) // PgUp, PgDn, End, Home, Left, Up, Right, Down
            || vkey == 0x2D || vkey == 0x2E   // Insert, Delete
            || vkey == 0x5B || vkey == 0x5C || vkey == 0x5D // LWin, RWin, Apps
            || vkey == 0x6F                   // Numpad Divide
            || vkey == 0xA3 || vkey == 0xA5;  // RControl, RMenu
    }
    public static IntPtr KeyLParam(uint scan, bool extended, bool up, bool previous, bool alt) {
        uint value = 1 | ((scan & 0xff) << 16);
        if (extended) value |= 1u << 24;
        if (alt) value |= 1u << 29;
        if (previous || up) value |= 1u << 30;
        if (up) value |= 1u << 31;
        return new IntPtr(unchecked((int)value));
    }
    void Key(Lease lease, IntPtr child, int vkey, bool up, bool? extendedOverride = null) {
        IntPtr heldChild;
        bool previous = lease.HeldKeys.TryGetValue(vkey, out heldChild);
        if (up && previous) child = heldChild;
        ValidateRecipient(lease, child);
        uint pid; uint thread = Win.GetWindowThreadProcessId(child, out pid);
        uint mapped = Win.MapVirtualKeyEx((uint)vkey, 4, Win.GetKeyboardLayout(thread));
        bool extended = extendedOverride.HasValue ? extendedOverride.Value : ((mapped & 0xff00) != 0 || IsExtendedVkey(vkey));
        bool alt = vkey == 0x12 || vkey == 0xa4 || vkey == 0xa5 || lease.HeldKeys.ContainsKey(0x12) || lease.HeldKeys.ContainsKey(0xa4) || lease.HeldKeys.ContainsKey(0xa5);
        if (!up) {
            lease.HeldKeys[vkey] = child;
            if (!previous && (vkey == 0x14 || vkey == 0x90 || vkey == 0x91)) lease.KeyToggles[vkey] ^= 1;
        }
        uint message = alt ? (up ? 0x0105u : 0x0104u) : (up ? 0x0101u : 0x0100u);
        uint rawFlags = (up ? 1u : 0u) | ((mapped & 0xff00) == 0xe100 ? 4u : extended ? 2u : 0u);
        if (!Virtual(lease, 4, rawFlags, lease.Position ?? new Win.Point(), lease.Buttons, child, 0, 0, (uint)vkey, mapped & 0xff, message)) {
            var parameter = KeyLParam(mapped, extended, up, previous, alt);
            if (lease.Attachment != null) lease.Attachment.Send(10, unchecked((uint)parameter.ToInt64()), lease.Position ?? new Win.Point(), lease.Buttons, child, 0, 0, (uint)vkey, mapped & 0xff, message);
            else SendRaw(lease, child, message, (uint)vkey, parameter);
            if (!up && lease.Attachment == null) {
                byte[] state = (byte[])lease.KeyToggles.Clone();
                foreach (var key in lease.HeldKeys.Keys) state[key] |= 0x80;
                state[0x10] |= (byte)(state[0xa0] | state[0xa1]);
                state[0x11] |= (byte)(state[0xa2] | state[0xa3]);
                state[0x12] |= (byte)(state[0xa4] | state[0xa5]);
                var output = new StringBuilder(16);
                int count = TranslateKey((uint)vkey, mapped, state, output, Win.GetKeyboardLayout(thread));
                uint characterMessage = count < 0 ? (alt ? 0x0107u : 0x0103u) : (alt ? 0x0106u : 0x0102u);
                for (int i = 0; i < Math.Min(Math.Abs(count), output.Length); i++) SendRaw(lease, child, characterMessage, output[i], parameter);
            }
        }
        if (up) lease.HeldKeys.Remove(vkey);
    }
    public static int TranslateKey(uint key, uint scan, byte[] state, StringBuilder output, IntPtr layout) {
        // Flag4 prevents ToUnicodeEx from changing the OS dead-key buffer.
        // Composed/dead-key text should use the explicit Unicode text operation.
        return Win.ToUnicodeEx(key, scan & 0xff, state, output, output.Capacity, 4, layout);
    }
    static bool Virtual(Lease lease, uint operation, uint flags, Win.Point p, uint buttons, IntPtr child, uint button, int delta, uint key, uint scan, uint message) {
        if (lease.Attachment == null) return false;
        return (lease.Attachment.Send(operation, flags, p, buttons, child, button, delta, key, scan, message) & 2) != 0;
    }
    public static void ValidateUnicode(string text) {
        if (text == null || text.Length > 4096 || text.IndexOf('\0') >= 0) throw new ArgumentException("Unicode text must contain at most4096 UTF16 code units and no NUL");
        for (int i = 0; i < text.Length; i++) {
            if (Char.IsHighSurrogate(text[i])) { if (++i >= text.Length || !Char.IsLowSurrogate(text[i])) throw new ArgumentException("Invalid Unicode surrogate pair"); }
            else if (Char.IsLowSurrogate(text[i])) throw new ArgumentException("Invalid Unicode surrogate pair");
        }
    }
    object Close(string id) {
        Lease lease; if (!leases.TryGetValue(id, out lease)) throw new InvalidOperationException("Unknown owned session lease");
        if (lease.Attachment != null) lease.Attachment.CancelRawFilter();
        lease.Overlay.Eligible = null; lease.Overlay.RefreshVisibility();
        var errors = new List<string>();
        bool canRelease = Win.IsWindow(lease.Root) && Win.IsWindowVisible(lease.Root) && !Win.IsIconic(lease.Root);
        if (canRelease || lease.Attachment == null) {
            foreach (var button in new string[] { "left", "right", "middle" }) {
                if ((lease.Buttons & ButtonMask(button)) != 0) try { Button(lease, button, "up"); } catch (Exception e) { if (canRelease) errors.Add(e.Message); }
            }
            foreach (var key in new List<int>(lease.HeldKeys.Keys)) try { Key(lease, lease.HeldKeys[key], key, true); } catch (Exception e) { if (canRelease) errors.Add(e.Message); }
        }
        if (lease.Attachment != null) {
            try { lease.Attachment.Dispose(); } catch (Exception e) { errors.Add(e.Message); }
            lease.RawFilterRestoration = lease.Attachment.LastRawFilterStatus;
        }
        lease.Overlay.Dispose(); Lease removed; leases.TryRemove(id, out removed);
        if (leases.IsEmpty) StopZOrderWatcher();
        if (errors.Count > 0) throw new InvalidOperationException("Session disposed; button cleanup failed: " + String.Join("; ", errors));
        return new { closed = true, rawPhysicalFilter = lease.RawFilterRestoration };
    }
    object Pause(Lease lease) {
        if (lease.PauseFailed) throw new InvalidOperationException("Pause previously unconfirmed; close the session");
        if (lease.Paused) return PauseAck(lease, new List<string>());
        lease.PauseRequested = true; lease.Paused = true;
        if (lease.Attachment != null) lease.Attachment.CancelRawFilter();
        lease.Overlay.RefreshVisibility();
        // Releases go through the virtual path while it still exists; their processing by the app stays uncertain.
        var uncertain = new List<string>();
        foreach (var button in new string[] { "left", "right", "middle" }) {
            if ((lease.Buttons & ButtonMask(button)) != 0) try { Button(lease, button, "up"); } catch (Exception e) { uncertain.Add(button + ": " + e.Message); }
        }
        foreach (var key in new List<int>(lease.HeldKeys.Keys)) try { Key(lease, lease.HeldKeys[key], key, true); } catch (Exception e) { uncertain.Add("vkey " + key + ": " + e.Message); }
        string detachFailure = null;
        lease.WasAttached = lease.Attachment != null;
        if (lease.Attachment != null) {
            try { lease.Attachment.Dispose(); } catch (Exception e) { detachFailure = e.Message; }
            lease.RawFilterRestoration = lease.Attachment.LastRawFilterStatus;
        }
        lease.Attachment = null;
        lease.Buttons = 0; lease.Captured = IntPtr.Zero; lease.HeldKeys.Clear(); lease.KeyboardTarget = IntPtr.Zero; lease.Position = null;
        Array.Clear(lease.KeyToggles, 0, lease.KeyToggles.Length);
        lease.Epoch++;
        bool overlayHidden = !lease.Overlay.IsHandleCreated || !Win.IsWindowVisible(lease.Overlay.Handle);
        if (detachFailure != null || !overlayHidden) {
            lease.PauseFailed = true;
            throw new InvalidOperationException("Pause not confirmed: " + (detachFailure ?? "overlay still visible") + "; virtual restoration unverified; no automatic retry");
        }
        return PauseAck(lease, uncertain);
    }
    static object PauseAck(Lease lease, List<string> uncertain) {
        return new { paused = true, session = lease.Id, epoch = lease.Epoch, dispatchSuspended = true, virtualApisPassThrough = true, physicalFilter = PhysicalFilterLabel(lease.RawFilterRestoration, lease.WasAttached), physicalFilterDisabled = true, rawPhysicalFilter = lease.RawFilterRestoration, heldKeys = lease.HeldKeys.Count, heldButtons = lease.Buttons, overlayHidden = true, pendingVirtualWork = 0, releaseUncertain = uncertain };
    }
    object Resume(Lease lease, Dictionary<string, object> args) {
        if (!lease.Paused || lease.PauseFailed) throw new InvalidOperationException("Session is not in a confirmed pause");
        if (Integer(Required(args, "epoch"), 1, Int32.MaxValue, "epoch") != lease.Epoch) throw new ArgumentException("Stale pause epoch");
        Validate(lease);
        if (lease.WasAttached) {
            foreach (var other in leases.Values) if (other != lease && other.Pid == lease.Pid && other.Attachment != null) throw new InvalidOperationException("Only one attachment per target PID is supported");
            lease.Attachment = new TargetAttachment(lease.Pid, lease.StartTicks, lease.Root, OwnerWindow);
        }
        lease.Paused = false; lease.PauseRequested = false; lease.UserInspecting = false;
        EnsureZOrderWatcher(); EnforceTargetBackground(lease.Root);
        var status = Obj(InputStatus(lease));
        status["resumed"] = true; status["epoch"] = lease.Epoch; status["virtualStateReset"] = true; status["observeBeforeActing"] = true;
        return status;
    }
    public void Shutdown() { foreach (var id in new List<string>(leases.Keys)) try { Close(id); } catch (Exception e) { Console.Error.WriteLine(e.Message); } StopZOrderWatcher(); }
    public object Dispatch(string method, Dictionary<string, object> args) {
        Win.Dpi();
        if (method == "status") return new { backend = "standalone-win32-messages", sessions = leases.Count, vendorRequired = false, keyboardSupported = true };
        if (method == "windows") {
            var windows = new List<object>();
            Win.EnumWindows(delegate(IntPtr hwnd, IntPtr data) {
                uint pid; Win.GetWindowThreadProcessId(hwnd, out pid);
                var title = new StringBuilder(512); Win.GetWindowText(hwnd, title, title.Capacity);
                if (Win.IsWindowVisible(hwnd) && !Win.IsIconic(hwnd) && title.Length > 0 && pid != Process.GetCurrentProcess().Id) try { windows.Add(Describe(hwnd)); } catch { }
                return true;
            }, IntPtr.Zero);
            return windows;
        }
        if (method == "open") {
            var root = Hwnd(Required(args, "targetHwnd")); uint pid;
            if (!Win.IsWindow(root) || Win.GetAncestor(root, 2) != root || Win.GetWindowThreadProcessId(root, out pid) == 0 || pid == Process.GetCurrentProcess().Id) throw new ArgumentException("Invalid top-level target HWND");
            var lease = new Lease { Id = Guid.NewGuid().ToString("N"), Root = root, Pid = pid, StartTicks = Start(pid) };
            Validate(lease);
            lease.Overlay = new CursorOverlay();
            lease.Overlay.TargetHwnd = root;
            lease.Overlay.Eligible = delegate { return CursorEligible(lease); };
            leases[lease.Id] = lease;
            SeedLastUserForeground();
            EnsureZOrderWatcher();
            EnforceTargetBackground(root);
            return new { session = lease.Id, targetHwnd = root.ToInt64().ToString(), targetPid = pid, targetProcessStartUtcTicks = lease.StartTicks.ToString(), target = Describe(root) };
        }
        if (method == "close") return Close(Text(args, "session", ""));
        var own = Owned(args, method != "input_status" && method != "pair_trace" && method != "pause");
        if (method == "pause") return Pause(own);
        if (method == "resume") return Resume(own, args);
        if (method != "input_status") {
            if (own.PauseFailed) throw new InvalidOperationException("Pause was not confirmed; only input_status or close allowed");
            if (own.Paused || own.PauseRequested) throw new PauseCancelledException("Session paused; action rejected; no automatic retry");
        }
        if (method == "cursor_theme") {
            var theme = ResolveTheme(args, own.Overlay.Theme);
            own.Overlay.SetTheme(theme);
            return new {
                ok = true,
                session = own.Id,
                provider = theme.Provider,
                primary = new int[] { theme.Primary.R, theme.Primary.G, theme.Primary.B },
                secondary = new int[] { theme.Secondary.R, theme.Secondary.G, theme.Secondary.B },
                excludeFromCapture = own.Overlay.ExcludeFromCaptureApplied
            };
        }
        if (method == "attach") {
            if (own.Attachment != null) throw new InvalidOperationException("Target attachment already active");
            foreach (var lease in leases.Values) if (lease.Pid == own.Pid && lease.Attachment != null) throw new InvalidOperationException("Only one attachment per target PID is supported");
            if (args.ContainsKey("provider") || args.ContainsKey("primary") || args.ContainsKey("secondary")) own.Overlay.SetTheme(ResolveTheme(args, own.Overlay.Theme));
            own.Attachment = new TargetAttachment(own.Pid, own.StartTicks, own.Root, OwnerWindow);
            own.UserInspecting = false;
            EnsureZOrderWatcher();
            EnforceTargetBackground(own.Root);
            return own.Attachment.Status();
        }
        if (method == "input_status") return InputStatus(own);
        if (method == "raw_filter") {
            object enabled;
            string profile = args.ContainsKey("profile") ? Text(args, "profile", "") : "exclusive-physical-isolation";
            if (!args.TryGetValue("enabled", out enabled) || !(enabled is bool)
                || (profile != "exclusive-physical-isolation" && profile != "physical-isolation" && profile != "raw-windowproc-individual")) {
                throw new ArgumentException("Explicit raw filter enabled boolean and supported isolation profile required");
            }
            if (own.Attachment == null) throw new InvalidOperationException("Raw filter requires own active attachment");
            var filterResult = own.Attachment.RawFilter((bool)enabled);
            if ((bool)enabled) {
                var target = own.KeyboardTarget != IntPtr.Zero && Win.IsWindow(own.KeyboardTarget) ? own.KeyboardTarget : own.Root;
                try { own.Attachment.Send(5, 3, new Win.Point(), own.Buttons, target, 0, 0, 0, 0, 0); } catch { }
            }
            return filterResult;
        }
        if (method == "pair_trace") {
            object enabled; if (!args.TryGetValue("enabled", out enabled) || !(enabled is bool)) throw new ArgumentException("Explicit pair trace enabled boolean required");
            if (own.Attachment == null) throw new InvalidOperationException("Pair trace requires own active attachment");
            return own.Attachment.PairTrace((bool)enabled);
        }
        if (method == "text") {
            string text = Text(args, "text", null); ValidateUnicode(text);
            var child = KeyboardRecipient(own, args);
            Virtual(own, 5, 0, own.Position ?? new Win.Point(), own.Buttons, child, 0, 0, 0, 0, 0);
            for (int i = 0; i < text.Length; i++) {
                Checkpoint(own);
                char unit = text[i];
                if (own.Attachment == null) SendRaw(own, child, 0x0102, unit, new IntPtr(1));
                else {
                    uint trailing = Char.IsHighSurrogate(unit) ? text[++i] : 0u;
                    own.Attachment.Send(8, 0, own.Position ?? new Win.Point(), own.Buttons, child, 0, 0, unit, trailing, 0x0102);
                }
            }
            EnforceIfForeground(own);
            return new { typedCodeUnits = text.Length, delivered = true };
        }
        if (method == "key") {
            int vkey = Integer(Required(args, "vkey"), 1, 254, "vkey");
            string action = Text(args, "action", "tap");
            if (action != "tap" && action != "down" && action != "up") throw new ArgumentException("Invalid key action");
            bool? extended = null;
            if (args.ContainsKey("extended")) {
                if (!(args["extended"] is bool)) throw new ArgumentException("Invalid extended flag");
                extended = (bool)args["extended"];
            }
            var child = KeyboardRecipient(own, args);
            Virtual(own, 5, 0, own.Position ?? new Win.Point(), own.Buttons, child, 0, 0, 0, 0, 0);
            if (action == "tap") {
                try { Key(own, child, vkey, false, extended); }
                finally { Key(own, child, vkey, true, extended); }
            } else Key(own, child, vkey, action == "up", extended);
            EnforceIfForeground(own);
            return new { keyed = true, vkey = vkey, action = action };
        }
        if (method == "move") { var p = Point(args); Move(own, p); return new { moved = true, position = new { x = p.X, y = p.Y } }; }
        if (method == "button") {
            string button = Text(args, "button", "left"), action = Text(args, "action", "tap"); ButtonMask(button);
            if (args.ContainsKey("x") || args.ContainsKey("y")) {
                var targetPoint = Point(args);
                if (!own.Position.HasValue || own.Position.Value.X != targetPoint.X || own.Position.Value.Y != targetPoint.Y) Move(own, targetPoint);
            }
            if (action == "tap") Tap(own, button); else Button(own, button, action);
            return new { clicked = true, button = button, action = action };
        }
        if (method == "smooth" || method == "drag") {
            int ticks = args.ContainsKey("ticks") ? Integer(args["ticks"], 15, 600, "ticks") : 15;
            Win.Point from;
            if (args.ContainsKey("from")) from = Point(args["from"]);
            else if (own.Position.HasValue) from = own.Position.Value;
            else throw new InvalidOperationException("Unknown start; provide from or move first");
            Win.Point to = method == "drag" ? Point(Required(args, "to")) : Point(args);
            Inside(own, from); Inside(own, to);
            if (method == "smooth") { if (args.ContainsKey("from")) Move(own, from); return Smooth(own, from, to, ticks); }
            string button = Text(args, "button", "left"); ButtonMask(button); Move(own, from);
            Exception failure = null;
            try { Button(own, button, "down"); return Smooth(own, from, to, ticks); }
            catch (Exception error) { failure = error; throw; }
            finally {
                try { Button(own, button, "up"); }
                catch (Exception error) { throw new InvalidOperationException("Drag release failed: " + (failure == null ? "" : failure.Message) + "; " + error.Message); }
            }
        }
        if (method == "scroll") {
            if (!own.Position.HasValue) throw new InvalidOperationException("Move cursor before scrolling");
            int delta = Integer(Required(args, "delta"), -12000, 12000, "delta"); bool horizontal = false;
            if (args.ContainsKey("horizontal")) { if (!(args["horizontal"] is bool)) throw new ArgumentException("Invalid horizontal flag"); horizontal = (bool)args["horizontal"]; }
            var p = own.Position.Value; Inside(own, p);
            uint flags = own.Buttons | unchecked((uint)((delta & 0xffff) << 16));
            var recipient = Recipient(own, p);
            uint message = horizontal ? 0x020eu : 0x020au;
            if (!Virtual(own, 3, horizontal ? 1u : 0u, p, own.Buttons, recipient, 0, delta, 0, 0, message)) Send(own, recipient, message, flags, p, true);
            EnforceIfForeground(own);
            return new { scrolled = true, delta = delta };
        }
        throw new ArgumentException("Unknown method " + method);
    }
    public static void SelfTest() {
        TargetAttachment.SelfTest();
        using (var cursor = new CursorOverlay()) {
            if (cursor.TopMost) throw new Exception("Agent cursor must not be global TopMost");
            if (!cursor.ExcludeFromCaptureApplied) throw new Exception("WDA_EXCLUDEFROMCAPTURE was not applied to cursor overlay");
            if (CursorOverlay.ResolveOverlayInsertAfter(IntPtr.Zero, cursor.Handle) != IntPtr.Zero) throw new Exception("Unbound target must not use HWND_TOPMOST");
            if (cursor.Theme == null || cursor.Theme.Provider != "claude" || cursor.Theme.Primary != Color.FromArgb(255, 140, 60) || cursor.Theme.Secondary != Color.FromArgb(217, 119, 87)) throw new Exception("Default claude palette mismatch");
            var anti = ResolveTheme(new Dictionary<string, object> { { "provider", "antigravity" } });
            var codex = ResolveTheme(new Dictionary<string, object> { { "provider", "codex" } });
            var custom = ResolveTheme(new Dictionary<string, object> { { "primary", new object[] { 10, 20, 30 } }, { "secondary", new object[] { 40, 50, 60 } } });
            if (anti.Primary != Color.FromArgb(96, 165, 250) || anti.Secondary != Color.FromArgb(37, 99, 235)) throw new Exception("Antigravity palette mismatch");
            if (codex.Primary != Color.FromArgb(205, 205, 212) || codex.Secondary != Color.FromArgb(112, 112, 122)) throw new Exception("Codex palette mismatch");
            if (custom.Primary != Color.FromArgb(10, 20, 30) || custom.Secondary != Color.FromArgb(40, 50, 60)) throw new Exception("Custom palette mismatch");
            cursor.SetTheme(anti);
            cursor.Eligible = delegate { return false; }; cursor.Place(new Win.Point { X = 1, Y = 2 }); cursor.RefreshVisibility();
            if (cursor.Visible || Win.IsWindowVisible(cursor.Handle)) throw new Exception("Denied cursor became visible");
        }
        var agyAlias = ResolveTheme(new Dictionary<string, object> { { "provider", "agy" } });
        if (agyAlias.Provider != "antigravity" || agyAlias.Primary != Color.FromArgb(96, 165, 250)) throw new Exception("agy alias mismatch");
        bool invalidThemeRejected = false; try { ResolveTheme(new Dictionary<string, object> { { "provider", "unknown-ai" } }); } catch (ArgumentException) { invalidThemeRejected = true; }
        if (!invalidThemeRejected) throw new Exception("Unknown cursor theme accepted");
        bool invalidProfileRejected = false;
        try {
            var e = new Engine();
            var f = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, Size = new Size(20, 20), StartPosition = FormStartPosition.Manual, Location = new Point(-32000, -32000) };
            // Verify raw_filter rejects unknown profiles before attachment check; unowned cursor_theme rejects cleanly.
            e.Dispatch("cursor_theme", new Dictionary<string, object> { { "session", "not-owned" }, { "provider", "codex" } });
        } catch (InvalidOperationException) { invalidProfileRejected = true; }
        if (!invalidProfileRejected) throw new Exception("Unowned cursor_theme accepted");
        using (var targetForm = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false })
        using (var aboveForm = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false })
        using (var overlay = new CursorOverlay()) {
            var th = targetForm.Handle; var ah = aboveForm.Handle; var oh = overlay.Handle;
            Win.SetWindowPos(ah, IntPtr.Zero, 0, 0, 10, 10, 0x0010 | 0x0001 | 0x0002);
            Win.SetWindowPos(th, ah, 0, 0, 10, 10, 0x0010 | 0x0001 | 0x0002);
            if (!IsWindowAbove(ah, th) || IsWindowAbove(th, ah)) {
                throw new Exception("IsWindowAbove Z-order detection mismatch");
            }
            if (CursorOverlay.ResolveOverlayInsertAfter(th, oh) != ah || CursorOverlay.IsTopMostWindow(oh)) {
                throw new Exception("Overlay Z-order did not track GW_HWNDPREV cleanly");
            }
        }
        var sampleLease = new Lease { Id = "pause-ack-check", WasAttached = true, RawFilterRestoration = new { physicalFilter = "disabled" } };
        var ackJson = new JavaScriptSerializer().Serialize(PauseAck(sampleLease, new List<string>()));
        if (ackJson.Contains("not-implemented") || !ackJson.Contains("\"disarmed\"")) throw new Exception("PauseAck returned stale physicalFilter: " + ackJson);
        if (ButtonMask("left") != 1 || ButtonMask("right") != 2 || ButtonMask("middle") != 16) throw new Exception("Button masks");
        var from = new Win.Point { X = -10, Y = 100 }; var to = new Win.Point { X = 300, Y = 0 };
        var last = Eased(from, to, 15, 15); if (last.X != 300 || last.Y != 0) throw new Exception("Endpoint");
        if (Eased(new Win.Point(), new Win.Point { X = -4 }, 1, 2).X != -3) throw new Exception("Negative half-pixel rounding");
        bool rejected = false; try { Integer(0.5, -10, 10, "fraction"); } catch (ArgumentException) { rejected = true; }
        if (!rejected) throw new Exception("Fraction accepted");
        rejected = false; try { new Engine().Dispatch("move", new Dictionary<string, object> { { "session", "not-owned" } }); } catch (InvalidOperationException) { rejected = true; }
        if (!rejected) throw new Exception("Unowned session accepted");
        if ((unchecked((uint)KeyLParam(0x2a, false, true, false, false).ToInt64()) & 0xc0000000u) != 0xc0000000u) throw new Exception("Key-up transition flags");
        if (!IsExtendedVkey(0x28) || !IsExtendedVkey(0x2E) || IsExtendedVkey(0x41)) throw new Exception("Extended virtual key classification mismatch");
        if ((unchecked((uint)KeyLParam(0x50, IsExtendedVkey(0x28), false, false, false).ToInt64()) & (1u << 24)) == 0) throw new Exception("Extended key bit 24 missing on ArrowDown");
        ValidateUnicode("IA ñ \ud83d\ude00");
        rejected = false; try { ValidateUnicode("\ud800"); } catch (ArgumentException) { rejected = true; }
        if (!rejected) throw new Exception("Invalid surrogate accepted");
        if (Console.InputEncoding.CodePage != 65001 || Console.OutputEncoding.CodePage != 65001) throw new Exception("Stdio must use UTF8");
        byte[] privateKeys = new byte[256]; privateKeys[0x11] = 0x80; privateKeys[0x41] = 0x80;
        var translated = new StringBuilder(16);
        if (TranslateKey(0x41, 0x1e, privateKeys, translated, Win.GetKeyboardLayout(0)) != 1 || translated[0] != 1) throw new Exception("Private modifier translation");
        // Control lane: a pause request is signalled while an earlier action is still blocked.
        var queue = new BlockingCollection<object[]>(); var started = new ManualResetEventSlim(false); var release = new ManualResetEventSlim(false);
        var lines = new List<string>(); string signalled = null;
        var worker = new Thread(delegate() {
            Pump.Work(queue, delegate(string method, Dictionary<string, object> p) {
                if (method == "slow") { started.Set(); release.Wait(5000); }
                if (method == "pause") throw new PauseCancelledException("fixture paused");
                return new { method = method };
            }, delegate { }, delegate(string line) { lock (lines) lines.Add(line); });
        });
        worker.Start();
        Pump.Read(new StringReader("{\"id\":1,\"method\":\"slow\",\"params\":{}}\n{\"id\":2,\"method\":\"pause\",\"params\":{\"session\":\"s1\"}}\n"), queue, delegate(string id) { signalled = id; }, delegate(string line) { lock (lines) lines.Add(line); });
        if (!started.Wait(5000) || release.IsSet || signalled != "s1") throw new Exception("Pause did not enter while an action was blocked");
        lock (lines) if (lines.Count != 0) throw new Exception("Blocked action answered early");
        release.Set(); if (!worker.Join(5000)) throw new Exception("Worker did not drain");
        if (lines.Count != 2 || !lines[0].Contains("\"id\":1") || !lines[1].Contains("\"id\":2") || !lines[1].Contains("\"code\":\"paused\"")) throw new Exception("Control lane replies out of order or untyped: " + String.Join(" | ", lines));
        var pending = new Lease { Id = "p" }; pending.PauseRequested = true;
        rejected = false; try { Checkpoint(pending); } catch (PauseCancelledException) { rejected = true; }
        if (!rejected) throw new Exception("Pending pause did not cancel the action at a checkpoint");
        if (CursorEligible(pending)) throw new Exception("Paused lease cursor eligible");
        rejected = false; try { new Engine().Dispatch("pause", new Dictionary<string, object> { { "session", "not-owned" } }); } catch (InvalidOperationException) { rejected = true; }
        if (!rejected) throw new Exception("Unowned pause accepted");
        using (var hostForm = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, Size = new Size(120, 80) })
        using (var editBox = new TextBox { Bounds = new Rectangle(10, 10, 100, 30) }) {
            hostForm.Controls.Add(editBox);
            var hHost = hostForm.Handle;
            var hEdit = editBox.Handle;
            var fbLease = new Lease { Id = "kbd-fallback", Root = hHost, Pid = (uint)Process.GetCurrentProcess().Id, StartTicks = Start((uint)Process.GetCurrentProcess().Id) };
            // Even before any click (KeyboardTarget == 0), ResolveDefaultKeyboardTarget must return edit/root cleanly.
            var resolved = ResolveDefaultKeyboardTarget(fbLease);
            if (resolved == IntPtr.Zero || (resolved != hEdit && resolved != hHost)) throw new Exception("KeyboardRecipient fallback failed: " + resolved);
        }
        using (var zEngine = new Engine())
        using (var targetForm = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, Size = new Size(40, 40) })
        using (var ownedDialog = new Form { FormBorderStyle = FormBorderStyle.None, ShowInTaskbar = false, Size = new Size(20, 20), Owner = targetForm }) {
            var activeLease = new Lease { Id = "z-active", Root = targetForm.Handle, Pid = 4242u, Paused = false };
            var pausedLease = new Lease { Id = "z-paused", Root = new IntPtr(2002), Pid = 5252u, Paused = true };
            var zLeases = new Lease[] { activeLease, pausedLease };
            var ownerWnd = new IntPtr(9001);
            var siblingSamePid = new IntPtr(1099);
            if (!Engine.IsOwnWindow(ownerWnd, 7777u, 9999u, ownerWnd, zLeases)) throw new Exception("Own owner window not recognized");
            if (!Engine.IsOwnWindow(new IntPtr(3003), 9999u, 9999u, ownerWnd, zLeases)) throw new Exception("Own PID window not recognized");
            if (!Engine.ShouldPushTargetTopLevel(zLeases, activeLease.Root, activeLease.Pid, true)) throw new Exception("Active target root must be pushed");
            if (!Engine.ShouldPushTargetTopLevel(zLeases, ownedDialog.Handle, activeLease.Pid, true)) throw new Exception("Owned dialog of active target must be pushed");
            if (Engine.ShouldPushTargetTopLevel(zLeases, siblingSamePid, activeLease.Pid, true)) throw new Exception("Unowned sibling top-level window sharing PID must NOT be pushed");
            if (!Engine.IsValidUserForeground(zLeases, siblingSamePid, activeLease.Pid, 9999u, ownerWnd, true, true, false)) throw new Exception("Sibling same-PID user window must be valid user foreground");
            if (Engine.ShouldPushTargetTopLevel(zLeases, activeLease.Root, activeLease.Pid, false)) throw new Exception("Non-top-level target child must not be pushed directly");
            if (Engine.ShouldPushTargetTopLevel(zLeases, pausedLease.Root, pausedLease.Pid, true)) throw new Exception("Paused target must not be pushed away");
            activeLease.UserInspecting = true;
            if (Engine.ShouldPushTargetTopLevel(zLeases, activeLease.Root, activeLease.Pid, true)) throw new Exception("Target must not be pushed while user is inspecting it");
            if (Engine.IsTargetForegroundWindow(zLeases, activeLease.Root, activeLease.Pid)) throw new Exception("Target must not bounce back while user is inspecting it");
            activeLease.UserInspecting = false;
            if (!Engine.IsTargetForegroundWindow(zLeases, activeLease.Root, activeLease.Pid)) throw new Exception("Active target foreground not detected");
            if (Engine.IsTargetForegroundWindow(zLeases, pausedLease.Root, pausedLease.Pid)) throw new Exception("Paused target must not trigger foreground steal restore");
            if (Engine.ShouldTrackUserForeground(zLeases, activeLease.Root, activeLease.Pid, 9999u, ownerWnd, true, true, false)) throw new Exception("Active target tracked as user foreground");
            if (Engine.ShouldTrackUserForeground(zLeases, pausedLease.Root, pausedLease.Pid, 9999u, ownerWnd, true, true, false)) throw new Exception("Paused target overwrote user foreground tracking");
            if (Engine.ShouldTrackUserForeground(zLeases, ownerWnd, 9999u, 9999u, ownerWnd, true, true, false)) throw new Exception("Own window tracked as user foreground");
            if (Engine.ShouldTrackUserForeground(zLeases, new IntPtr(4004), 8888u, 9999u, ownerWnd, true, false, false)) throw new Exception("Hidden window tracked as user foreground");
            if (!Engine.ShouldTrackUserForeground(zLeases, new IntPtr(4004), 8888u, 9999u, ownerWnd, true, true, false)) throw new Exception("Valid user window rejected from foreground tracking");
            if (!Engine.IsValidUserForeground(zLeases, new IntPtr(4004), 8888u, 9999u, ownerWnd, true, true, false)) throw new Exception("Valid user foreground helper rejected user window");
            if (!Engine.IsShellSwitcherClass("Shell_TrayWnd") || !Engine.IsShellSwitcherClass("XamlExplorerHostIslandWindow") || Engine.IsShellSwitcherClass("Chrome_WidgetWin_1")) {
                throw new Exception("Shell switcher class check mismatch");
            }
        }
        Console.WriteLine("{\"passed\":15,\"actuation\":false,\"inputCodePage\":65001,\"outputCodePage\":65001,\"unicode\":\"IA \u00f1 \ud83d\ude00\",\"translationControlCode\":1}");
    }
}

// Stdin reader never waits for an action, so a pause request is signalled while the worker is busy.
// The worker runs one request at a time; replies keep request order.
public static class Pump {
    static readonly object output = new object();
    static void Reply(Action<string> write, object id, object result) {
        var json = new JavaScriptSerializer(); string line = json.Serialize(new { id = id, result = result });
        lock (output) write(line);
    }
    static void Fail(Action<string> write, object id, Exception error) {
        while (error.InnerException != null) error = error.InnerException;
        var json = new JavaScriptSerializer();
        string code = error is PauseCancelledException ? "paused" : error is ArgumentException ? "invalid_argument" : "native_error";
        string line = json.Serialize(new { id = id, error = new { code = code, message = error.Message } });
        lock (output) write(line);
    }
    public static void Read(TextReader input, BlockingCollection<object[]> queue, Action<string> pauseSignal, Action<string> write) {
        var json = new JavaScriptSerializer(); string line;
        try {
            while ((line = input.ReadLine()) != null) {
                object id = null;
                try {
                    if (line.Length > 65536) throw new ArgumentException("Request exceeds 64KiB");
                    var request = Engine.Obj(json.DeserializeObject(line)); id = request.ContainsKey("id") ? request["id"] : null;
                    string method = request.ContainsKey("method") ? request["method"] as string : null;
                    if (method == null) throw new ArgumentException("Missing method");
                    var parameters = request.ContainsKey("params") ? Engine.Obj(request["params"]) : new Dictionary<string, object>();
                    object session;
                    if (method == "pause" && parameters.TryGetValue("session", out session) && session is string) pauseSignal((string)session);
                    queue.Add(new object[] { id, method, parameters });
                    if (method == "shutdown") break;
                } catch (Exception error) { Fail(write, id, error); }
            }
        } finally { queue.CompleteAdding(); }
    }
    public static void Work(BlockingCollection<object[]> queue, Func<string, Dictionary<string, object>, object> invoke, Action shutdown, Action<string> write) {
        foreach (var item in queue.GetConsumingEnumerable()) {
            string method = (string)item[1];
            if (method == "shutdown") { shutdown(); Reply(write, item[0], new { closed = true }); return; }
            try { Reply(write, item[0], invoke(method, (Dictionary<string, object>)item[2])); }
            catch (Exception error) { Fail(write, item[0], error); }
        }
    }
}

public static class Program {
    [STAThread] public static void Main(string[] args) {
        Console.InputEncoding = new UTF8Encoding(false, true);
        Console.OutputEncoding = new UTF8Encoding(false, true);
        try { if (!Win.SetProcessDpiAwarenessContext(new IntPtr(-4))) Win.SetProcessDPIAware(); } catch (EntryPointNotFoundException) { Win.SetProcessDPIAware(); }
        if (args.Length == 1 && args[0] == "--self-test") { Engine.SelfTest(); return; }
        Application.EnableVisualStyles();
        var context = new ApplicationContext(); var dispatch = new Control(); var handle = dispatch.Handle; var engine = new Engine { OwnerWindow = handle };
        var queue = new BlockingCollection<object[]>();
        Action<string> write = delegate(string line) { Console.WriteLine(line); Console.Out.Flush(); };
        new Thread(delegate() { Pump.Read(Console.In, queue, engine.SignalPause, write); }) { IsBackground = true }.Start();
        new Thread(delegate() {
            Pump.Work(queue, delegate(string method, Dictionary<string, object> parameters) {
                return dispatch.Invoke(new Func<object>(delegate { return engine.Dispatch(method, parameters); }));
            }, delegate { dispatch.Invoke(new Action(delegate { engine.Shutdown(); })); }, write);
            try { dispatch.Invoke(new Action(delegate { engine.Shutdown(); context.ExitThread(); })); } catch { }
        }) { IsBackground = true }.Start();
        Application.Run(context); engine.Dispose(); dispatch.Dispose();
    }
}

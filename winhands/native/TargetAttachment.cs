using System;
using System.ComponentModel;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Threading;

// The stdin control lane can revoke filtering without waiting for either GUI thread.
sealed class RawFilterStopSignal : IDisposable {
    readonly object gate = new object();
    EventWaitHandle signal;
    bool cancelled, disposed;
    public bool Created { get { lock (gate) return signal != null; } }
    public bool Stopped { get { lock (gate) return cancelled || disposed || signal != null && signal.WaitOne(0); } }
    public void Prepare(string nonce) {
        lock (gate) {
            if (cancelled || disposed) throw new PauseCancelledException("Raw filter enable cancelled; no automatic retry");
            if (signal == null) signal = new EventWaitHandle(false, EventResetMode.ManualReset, "Local\\REA.RawFilter.Stop." + nonce);
            else signal.Reset();
        }
    }
    public void Stop(bool cancel) { lock (gate) { cancelled |= cancel; if (signal != null) signal.Set(); } }
    public void Dispose() { lock (gate) { disposed = cancelled = true; if (signal != null) { signal.Set(); signal.Dispose(); signal = null; } } }
}

// Explicit same-user x64 attachment to our own DLL. No privileges are enabled.
sealed class TargetAttachment : IDisposable {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct Init {
        public uint Version, Size, OwnerPid, Reserved;
        public ulong OwnerStart, Root, Control;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 40)] public string Nonce;
        public int Status, Reserved2;
    }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct Command {
        public uint Version, Size, Operation, Flags;
        public int X, Y, Delta;
        public uint Buttons, Button, Vkey, Scan, Message;
        public ulong Child;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 40)] public string Nonce;
    }
    [StructLayout(LayoutKind.Sequential)] struct CopyData { public UIntPtr Kind; public int Size; public IntPtr Data; }
    [StructLayout(LayoutKind.Sequential)] struct ProcessTimes { public uint Low, High; }
    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool IsWow64Process2(IntPtr process, out ushort machine, out ushort native);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool ProcessIdToSessionId(uint pid, out uint session);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool GetProcessInformation(IntPtr process, int kind, out uint value, uint size);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool GetTokenInformation(IntPtr token, int kind, IntPtr data, int size, out int needed);
    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr VirtualAllocEx(IntPtr process, IntPtr address, UIntPtr size, uint allocation, uint protection);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool VirtualFreeEx(IntPtr process, IntPtr address, UIntPtr size, uint kind);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool WriteProcessMemory(IntPtr process, IntPtr address, byte[] data, UIntPtr size, out UIntPtr written);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool ReadProcessMemory(IntPtr process, IntPtr address, byte[] data, UIntPtr size, out UIntPtr read);
    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr CreateRemoteThread(IntPtr process, IntPtr security, UIntPtr stack, IntPtr start, IntPtr parameter, uint flags, IntPtr id);
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr handle, uint timeout);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr GetModuleHandle(string name);
    [DllImport("kernel32.dll", CharSet = CharSet.Ansi)] static extern IntPtr GetProcAddress(IntPtr module, string name);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern IntPtr LoadLibraryEx(string path, IntPtr file, uint flags);
    [DllImport("kernel32.dll")] static extern bool FreeLibrary(IntPtr module);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool GetModuleHandleEx(uint flags, IntPtr address, out IntPtr module);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern uint GetModuleFileName(IntPtr module, StringBuilder path, int size);

    IntPtr process, control, ownerWindow;
    Mutex ownership;
    readonly string nonce = Guid.NewGuid().ToString("N");
    readonly RawFilterStopSignal rawFilterStop = new RawFilterStopSignal();
    bool detached;
    public object LastRawFilterStatus { get; private set; }

    static void Check(bool ok, string operation) { if (!ok) throw new Win32Exception(Marshal.GetLastWin32Error(), operation); }
    static byte[] Bytes(object value) {
        int size = Marshal.SizeOf(value); IntPtr data = Marshal.AllocHGlobal(size);
        try { Marshal.StructureToPtr(value, data, false); var bytes = new byte[size]; Marshal.Copy(data, bytes, 0, size); return bytes; }
        finally { Marshal.FreeHGlobal(data); }
    }
    static T Value<T>(byte[] bytes) {
        IntPtr data = Marshal.AllocHGlobal(bytes.Length);
        try { Marshal.Copy(bytes, 0, data, bytes.Length); return (T)Marshal.PtrToStructure(data, typeof(T)); }
        finally { Marshal.FreeHGlobal(data); }
    }
    static IntPtr TokenData(IntPtr token, int kind) {
        int needed; GetTokenInformation(token, kind, IntPtr.Zero, 0, out needed);
        if (needed < 4 || needed > 65536) throw new InvalidOperationException("Cannot validate process token");
        IntPtr data = Marshal.AllocHGlobal(needed);
        try { Check(GetTokenInformation(token, kind, data, needed, out needed), "Read process token"); return data; }
        catch { Marshal.FreeHGlobal(data); throw; }
    }
    static void ValidateToken(IntPtr target) {
        IntPtr token; Check(OpenProcessToken(target, 8, out token), "Open target token");
        try {
            IntPtr data = TokenData(token, 1);
            try {
                var sid = new SecurityIdentifier(Marshal.ReadIntPtr(data));
                if (!sid.Equals(WindowsIdentity.GetCurrent().User)) throw new InvalidOperationException("Only same-user targets are supported");
            } finally { Marshal.FreeHGlobal(data); }
            data = TokenData(token, 20);
            try { if (Marshal.ReadInt32(data) != 0) throw new InvalidOperationException("elevated-uipi-target: Elevated targets are unsupported; no privilege fallback"); }
            finally { Marshal.FreeHGlobal(data); }
            data = TokenData(token, 25);
            try {
                var sid = new SecurityIdentifier(Marshal.ReadIntPtr(data));
                var parts = sid.Value.Split('-'); int level = Int32.Parse(parts[parts.Length - 1]);
                if (level >= 0x3000) throw new InvalidOperationException("elevated-uipi-target: High-integrity targets are unsupported");
            } finally { Marshal.FreeHGlobal(data); }
        } finally { CloseHandle(token); }
    }
    static IntPtr Module(uint pid, string file) {
        using (var target = Process.GetProcessById((int)pid)) {
            foreach (ProcessModule module in target.Modules) if (String.Equals(Path.GetFullPath(module.FileName), Path.GetFullPath(file), StringComparison.OrdinalIgnoreCase)) return module.BaseAddress;
        }
        return IntPtr.Zero;
    }
    static IntPtr RemoteLoader(uint pid) {
        var loader = GetProcAddress(GetModuleHandle("kernel32.dll"), "LoadLibraryW"); IntPtr containing = IntPtr.Zero;
        Check(loader != IntPtr.Zero && GetModuleHandleEx(4 | 2, loader, out containing), "Resolve loader module");
        var path = new StringBuilder(32768); Check(GetModuleFileName(containing, path, path.Capacity) != 0, "Resolve loader path");
        var remote = Module(pid, path.ToString()); if (remote == IntPtr.Zero) throw new InvalidOperationException("Target loader module not found");
        return new IntPtr(remote.ToInt64() + loader.ToInt64() - containing.ToInt64());
    }
    IntPtr Allocate(byte[] bytes) {
        var remote = VirtualAllocEx(process, IntPtr.Zero, new UIntPtr((uint)bytes.Length), 0x3000, 4);
        Check(remote != IntPtr.Zero, "Allocate target initialization"); UIntPtr written;
        try { Check(WriteProcessMemory(process, remote, bytes, new UIntPtr((uint)bytes.Length), out written) && written.ToUInt64() == (ulong)bytes.Length, "Write target initialization"); return remote; }
        catch { VirtualFreeEx(process, remote, UIntPtr.Zero, 0x8000); throw; }
    }
    void Call(IntPtr function, IntPtr payload) {
        var thread = CreateRemoteThread(process, IntPtr.Zero, UIntPtr.Zero, function, payload, 0, IntPtr.Zero);
        Check(thread != IntPtr.Zero, "Start own DLL initialization");
        try {
            uint waited = WaitForSingleObject(thread, 7000);
            if (waited != 0) throw new TimeoutException("Own DLL initialization outcome unknown; payload retained, no automatic retry");
        } finally { CloseHandle(thread); }
    }
    public TargetAttachment(uint pid, long startTicks, IntPtr root, IntPtr sender) {
        ownerWindow = sender;
        bool created; ownership = new Mutex(true, "Local\\REA.TargetInput." + pid + "." + startTicks, out created);
        if (!created) { ownership.Dispose(); ownership = null; throw new InvalidOperationException("Target PID already has an attachment lease"); }
        try {
            // Query-only validation happens before requesting remote-write rights.
            using (var target = Process.GetProcessById((int)pid)) {
                if (target.StartTime.ToUniversalTime().Ticks != startTicks) throw new InvalidOperationException("Target process identity changed");
                var query = OpenProcess(0x1000, false, pid); Check(query != IntPtr.Zero, "Query target");
                try {
                    ushort machine, native; Check(IsWow64Process2(query, out machine, out native), "Validate target architecture");
                    if (machine != 0 || native != 0x8664) throw new InvalidOperationException("non-x64-target: Only native Windows x64 targets are supported");
                    uint targetSession, ownerSession = 0;
                    Check(ProcessIdToSessionId(pid, out targetSession) && ProcessIdToSessionId((uint)Process.GetCurrentProcess().Id, out ownerSession), "Read process sessions");
                    if (targetSession != ownerSession) throw new InvalidOperationException("cross-session-target: Cross-session targets are unsupported");
                    uint protection; Check(GetProcessInformation(query, 7, out protection, 4), "Read target protection level");
                    if (protection != 0xfffffffe) throw new InvalidOperationException("protected-process: Protected targets are unsupported");
                    ValidateToken(query);
                } finally { CloseHandle(query); }
            }
            process = OpenProcess(0x1000 | 0x2 | 0x8 | 0x10 | 0x20, false, pid); Check(process != IntPtr.Zero, "Open explicit target for own DLL");
            string path = Path.GetFullPath(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "OwnTargetInput.dll"));
            if (!File.Exists(path)) throw new FileNotFoundException("Build own TargetInput DLL first", path);
            IntPtr module = Module(pid, path);
            if (module == IntPtr.Zero) {
                IntPtr remotePath = Allocate(Encoding.Unicode.GetBytes(path + "\0")); bool completed = false;
                try { Call(RemoteLoader(pid), remotePath); completed = true; }
                finally { if (completed) VirtualFreeEx(process, remotePath, UIntPtr.Zero, 0x8000); }
                module = Module(pid, path);
                if (module == IntPtr.Zero) throw new InvalidOperationException("Own DLL was not loaded in target");
            }
            var local = LoadLibraryEx(path, IntPtr.Zero, 1); Check(local != IntPtr.Zero, "Map own DLL exports");
            long offset;
            try { var entry = GetProcAddress(local, "REA_Initialize"); if (entry == IntPtr.Zero) throw new InvalidOperationException("Own DLL initialization export absent"); offset = entry.ToInt64() - local.ToInt64(); }
            finally { FreeLibrary(local); }
            using (var owner = Process.GetCurrentProcess()) {
                var init = new Init { Version = 1, Size = 128, OwnerPid = (uint)owner.Id, OwnerStart = (ulong)owner.StartTime.ToUniversalTime().ToFileTimeUtc(), Root = (ulong)root.ToInt64(), Nonce = nonce };
                var bytes = Bytes(init); var payload = Allocate(bytes); bool completed = false;
                try {
                    Call(new IntPtr(module.ToInt64() + offset), payload); completed = true; UIntPtr read;
                    Check(ReadProcessMemory(process, payload, bytes, new UIntPtr((uint)bytes.Length), out read) && read.ToUInt64() == (ulong)bytes.Length, "Read own DLL handshake");
                    init = Value<Init>(bytes);
                    if (init.Status != 1 || init.Control == 0) throw new InvalidOperationException("Own DLL initialization rejected: " + init.Status + "; hook diagnostic " + init.Reserved2);
                    control = new IntPtr((long)init.Control); uint controlPid;
                    if (Win.GetWindowThreadProcessId(control, out controlPid) == 0 || controlPid != pid) throw new InvalidOperationException("Own DLL handshake target mismatch");
                } finally { if (completed) VirtualFreeEx(process, payload, UIntPtr.Zero, 0x8000); }
            }
        } catch { Dispose(); throw; }
    }
    public ulong Send(uint operation, uint flags, Win.Point position, uint buttons, IntPtr child, uint button, int delta, uint vkey, uint scan, uint message) {
        if (detached || control == IntPtr.Zero) throw new InvalidOperationException("Target attachment is not active");
        var command = new Command { Version = 1, Size = 136, Operation = operation, Flags = flags, X = position.X, Y = position.Y, Buttons = buttons, Child = (ulong)child.ToInt64(), Button = button, Delta = delta, Vkey = vkey, Scan = scan, Message = message, Nonce = nonce };
        byte[] bytes = Bytes(command); var data = Marshal.AllocHGlobal(bytes.Length); var envelope = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(CopyData)));
        try {
            Marshal.Copy(bytes, 0, data, bytes.Length);
            Marshal.StructureToPtr(new CopyData { Kind = new UIntPtr(0x52454132), Size = bytes.Length, Data = data }, envelope, false);
            UIntPtr result; Win.SetLastError(0);
            if (Win.SendMessageTimeout(control, 0x004a, new UIntPtr((ulong)ownerWindow.ToInt64()), envelope, 2 | 0x20, 3500, out result) == IntPtr.Zero) throw new InvalidOperationException("Target attachment dispatch failed/timed out; outcome unknown; no automatic retry (Win32 " + Marshal.GetLastWin32Error() + ")");
            if ((result.ToUInt64() & 1) == 0) throw new InvalidOperationException("Target attachment rejected input or focus/raw delivery failed; outcome unknown; no automatic retry");
            return result.ToUInt64();
        } finally { Marshal.FreeHGlobal(envelope); Marshal.FreeHGlobal(data); }
    }
    public object Status() {
        ulong result = Send(6, 0, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
            return new { active = true, scope = "target-process", rawData = true, rawBuffer = true, rawReadCount = result >> 16, rawDeliveryFailure = (result & 4) != 0, rawOverflow = (result & 8) != 0, inputQueueFailed = (result & 16) != 0, keyboardScopeActive = (result & 32) != 0, keyboardRestoreUnknown = (result & 64) != 0, keyboardQueueScope = "fresh-isolated-target-thread-only; pre-existing invisible queue sharing not detected", inputAcknowledgement = "message-pump-consumed-only", dllRetainedInertAfterClose = true, rawPhysicalFilter = RawFilterStatus() };
    }
    public void CancelRawFilter() { rawFilterStop.Stop(true); }
    static string UnsupportedReasonName(ulong code) {
        switch (code) {
            case 1: return "unsupported-raw-pump";
            case 2: return "directinput-unsupported";
            case 3: return "input-queue-failed";
            case 4: return "header-read-fault";
            case 5: return "stop-signaled";
            case 6: return "unhookable-input-path";
            default: return null;
        }
    }
    public object RawFilter(bool enabled) {
        if (!enabled) rawFilterStop.Stop(false);
        else {
            if (rawFilterStop.Created) { rawFilterStop.Stop(false); Send(13, 0, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0); }
            rawFilterStop.Prepare(nonce);
        }
        try {
            try {
                Send(13, enabled ? 1u : 0u, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
            } catch (Exception error) {
                if (enabled) {
                    string reason = null;
                    try {
                        var status = RawFilterStatus();
                        LastRawFilterStatus = status;
                        ulong raw = Send(14, 0, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
                        reason = UnsupportedReasonName((raw >> 12) & 0xf);
                    } catch { }
                    if (!String.IsNullOrEmpty(reason)) {
                        throw new InvalidOperationException("Physical isolation incompatible (" + reason + "); no silent shared fallback: " + error.Message, error);
                    }
                }
                throw;
            }
            if (enabled && rawFilterStop.Stopped) throw new PauseCancelledException("Raw filter enable cancelled before acknowledgement");
            LastRawFilterStatus = RawFilterStatus();
            return LastRawFilterStatus;
        } catch { rawFilterStop.Stop(false); throw; }
    }
    public object RawFilterStatus() {
        ulong status = Send(14, 0, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
        ulong rawMouse = Send(14, 1, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        ulong rawKeyboard = Send(14, 2, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        ulong errors = Send(14, 3, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        ulong clientMouse = Send(14, 4, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        ulong clientKey = Send(14, 5, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        ulong synthetic = Send(14, 6, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        ulong subclassed = Send(14, 7, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0) >> 1;
        bool active = (status & 2) != 0;
        bool installed = (status & 4) != 0;
        bool faulted = (status & 8) != 0;
        bool supported = (status & 16) != 0;
        bool directInput = (status & 32) != 0;
        string unsupportedReason = UnsupportedReasonName((status >> 12) & 0xf);
        string physicalFilter = active ? "active" : (faulted ? "faulted" : (!supported ? "unsupported" : "disabled"));
        string mode = faulted ? "faulted" : (!supported ? "unsupported" : (active ? "exclusive-physical-isolation" : "disabled"));
        ulong totalMouseDrops = rawMouse + clientMouse;
        ulong totalKeyDrops = rawKeyboard + clientKey;
        return new {
            mode = mode,
            active = active,
            supported = supported,
            unsupportedReason = unsupportedReason,
            physicalFilter = physicalFilter,
            profile = "exclusive-physical-isolation",
            scope = "target-window-tree",
            enabled = active,
            filterDisabled = !active,
            subclassInstalled = installed,
            subclassRemoved = !installed,
            subclassedWindows = subclassed,
            faulted = faulted,
            directInputDetected = directInput,
            rawDataIsolated = active && (status & 2) != 0,
            rawBufferIsolated = (status & 256) != 0,
            legacyMouseIsolated = (status & 64) != 0,
            legacyKeyIsolated = (status & 128) != 0,
            physicalMouseDrops = totalMouseDrops,
            physicalKeyDrops = totalKeyDrops,
            syntheticDeliveries = synthetic,
            droppedMouse = rawMouse,
            droppedKeyboard = rawKeyboard,
            droppedLegacyMouse = clientMouse,
            droppedLegacyKeyboard = clientKey,
            headerReadErrors = errors,
            ownership = "own-synthetic-vs-non-own-physical"
        };
    }
    public object PairTrace(bool enabled) {
        Send(11, enabled ? 1u : 0u, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
        if (enabled) return new { enabled = true, capacity = 128, scope = "owned-virtual-surrogate-pairs-only" };
        ulong header = Send(12, 0, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
        uint count = (uint)((header >> 8) & 255);
        if (count > 128) throw new InvalidOperationException("Invalid bounded pair trace size");
        var records = new List<object>();
        string[] names = { "sequence", "pairId", "kind", "api", "unit", "flags", "filterLow", "filterHigh", "dispatchDepth", "threadId", "hwndLow", "hwndHigh", "messageTime", "targetThreadId" };
        for (uint index = 0; index < count; index++) {
            var record = new Dictionary<string, object>();
            for (uint field = 1; field <= names.Length; field++) record[names[field - 1]] = Send(12, field, new Win.Point(), 0, IntPtr.Zero, 0, 0, index, 0, 0) >> 1;
            record["hwnd"] = (((ulong)record["hwndHigh"] << 32) | (ulong)record["hwndLow"]).ToString();
            records.Add(record);
        }
        return new { enabled = false, capacity = 128, overflow = (header & 65536) != 0, scope = "owned-virtual-surrogate-pairs-only", records = records };
    }
    public void Dispose() {
        Exception failure = null;
        CancelRawFilter();
        if (!detached && control != IntPtr.Zero) try { LastRawFilterStatus = RawFilter(false); } catch (Exception error) { failure = error; }
        if (!detached && control != IntPtr.Zero) try {
            ulong result = Send(7, 0, new Win.Point(), 0, IntPtr.Zero, 0, 0, 0, 0, 0);
            if ((result & 96) != 0) throw new InvalidOperationException("Hooks disarmed; target-thread keyboard restoration pending or unknown; do not claim cleanup complete");
        } catch (Exception error) { failure = error; }
        detached = true; control = IntPtr.Zero;
        if (process != IntPtr.Zero) { CloseHandle(process); process = IntPtr.Zero; }
        if (ownership != null) { ownership.ReleaseMutex(); ownership.Dispose(); ownership = null; }
        rawFilterStop.Dispose();
        if (failure != null) throw new InvalidOperationException("Attachment detach not confirmed; outcome unknown; no automatic retry: " + failure.Message, failure);
    }
    public static void SelfTest() {
        if (Marshal.SizeOf(typeof(Init)) != 128 || Marshal.SizeOf(typeof(Command)) != 136) throw new Exception("Attachment x64 ABI mismatch");
        string nonce = Guid.NewGuid().ToString("N");
        using (var stop = new RawFilterStopSignal()) {
            stop.Prepare(nonce);
            using (var receiver = EventWaitHandle.OpenExisting("Local\\REA.RawFilter.Stop." + nonce)) {
                if (receiver.WaitOne(0)) throw new Exception("Raw filter stop started signalled");
                // Simulate a blocked target: revocation needs no GUI pump or control ACK.
                stop.Stop(true);
                if (!receiver.WaitOne(0)) throw new Exception("Raw filter stop required a target pump");
                bool rejected = false; try { stop.Prepare(nonce); } catch (PauseCancelledException) { rejected = true; }
                if (!rejected || !receiver.WaitOne(0)) throw new Exception("Cancelled raw filter enable reset the stop event");
            }
        }
    }
}

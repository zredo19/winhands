#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <commctrl.h>
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>
#include "TargetInputProtocol.h"
#include "../third_party/minhook/include/MinHook.h"

namespace {
HMODULE moduleHandle;
std::atomic<bool> enabled{false};
std::mutex stateMutex;
std::mutex initializationMutex;
HANDLE workerThread = nullptr;
ReaInit configuration{};
HANDLE ownerHandle = nullptr;
HWND controlWindow = nullptr;
POINT cursor{};
HWND focusWindow = nullptr, captureWindow = nullptr;
BYTE keys[256]{}, pressed[256]{};
UINT buttons = 0;
bool hooksCreated = false;
std::uint64_t nextToken = 1, rawReads = 0, rawPackets = 0, rawFailures = 0, overflows = 0;
HANDLE mouseDevice = nullptr, keyboardDevice = nullptr;

enum RawUnsupportedReason : std::uint32_t {
    RAW_REASON_NONE = 0,
    RAW_REASON_UNSUPPORTED_PUMP = 1,
    RAW_REASON_DIRECTINPUT = 2,
    RAW_REASON_INPUT_QUEUE_FAILED = 3,
    RAW_REASON_HEADER_FAULT = 4,
    RAW_REASON_STOP_SIGNALED = 5,
    RAW_REASON_UNHOOKABLE_PATH = 6
};

struct RawFilterState {
    HWND root = nullptr;
    DWORD thread = 0;
    ULONG_PTR generation = 0;
    HANDLE stop = nullptr;
    std::atomic<bool> armed{false}, installed{false}, faulted{false};
    std::atomic<std::uint32_t> unsupportedReason{RAW_REASON_NONE};
    std::atomic<std::uint64_t> mouseDrops{0}, keyboardDrops{0}, headerErrors{0};
    std::atomic<std::uint64_t> clientMouseDrops{0}, clientKeyDrops{0}, syntheticDeliveries{0};
    std::mutex subclassMutex;
    std::vector<HWND> subclassedWindows;
    ~RawFilterState() { if (stop) CloseHandle(stop); }
};
std::shared_ptr<RawFilterState> rawFilter;
std::atomic<std::uint32_t> rawFilterReason{RAW_REASON_NONE};
ULONG_PTR rawFilterGeneration = 0;
constexpr UINT_PTR rawFilterSubclassId = 0x52454152;
LRESULT CALLBACK RawFilterSubclass(HWND, UINT, WPARAM, LPARAM, UINT_PTR, DWORD_PTR);
struct RawFilterJob {
    std::shared_ptr<RawFilterState> filter;
    bool install = false;
    std::atomic<bool> cancelled{false}, succeeded{false};
    HANDLE done = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    ~RawFilterJob() { if (done) CloseHandle(done); }
};
std::shared_ptr<RawFilterJob> rawFilterJob;

struct Registration { USHORT usage; DWORD flags; HWND target; };
std::vector<Registration> registrations;
struct Packet {
    RAWINPUT input{};
    UINT bytes = 0;
    bool read = false;
    bool delivered = false;
    DWORD thread = 0;
    HWND target = nullptr;
};
std::unordered_map<ULONG_PTR, std::shared_ptr<Packet>> packets;
std::deque<ULONG_PTR> pendingPackets;
UINT rawNotice = 0;
UINT inputNotice = 0;
struct InputJob {
    MSG message{};
    MSG trailingMessage{};
    bool hasTrailingMessage = false, trailingDelivered = false;
    UINT traceId = 0;
    BYTE keyboard[256]{};
    bool keyMessage = false;
    DWORD thread = 0;
    HANDLE done = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    bool delivered = false, acknowledged = false, cancelled = false;
    ~InputJob() { if (done) CloseHandle(done); }
};
std::unordered_map<ULONG_PTR, std::shared_ptr<InputJob>> queuedInputs;
thread_local std::shared_ptr<InputJob> currentInput;
thread_local unsigned characterDispatchDepth = 0;
std::atomic<bool> inputQueueFailed{false};
std::atomic<unsigned> keyboardScopes{0};
std::atomic<bool> keyboardRestoreFailed{false};
std::atomic<bool> virtualActivated{false};
std::atomic<int> virtualActivationDepth{0};
std::mutex pairTraceMutex;
struct PairTraceRecord { UINT fields[14]{}; };
PairTraceRecord pairTrace[128]{};
UINT pairTraceCount = 0;
bool pairTraceEnabled = false, pairTraceOverflow = false;
void RecordPairTrace(const std::shared_ptr<InputJob>& job, const MSG* message, UINT kind, UINT api = 0, UINT flags = 0, UINT low = 0, UINT high = 0) {
    if (!job || !job->hasTrailingMessage || !message || message->message != WM_CHAR || message->hwnd != job->message.hwnd || message->time != job->message.time || (message->wParam != job->message.wParam && message->wParam != job->trailingMessage.wParam)) return;
    std::lock_guard<std::mutex> lock(pairTraceMutex);
    if (!pairTraceEnabled) return;
    if (pairTraceCount == 128) { pairTraceOverflow = true; return; }
    const auto hwnd = reinterpret_cast<std::uint64_t>(message->hwnd);
    PairTraceRecord record{{pairTraceCount + 1, job->traceId, kind, api, static_cast<UINT>(message->wParam), flags, low, high, characterDispatchDepth, GetCurrentThreadId(), static_cast<UINT>(hwnd), static_cast<UINT>(hwnd >> 32), message->time, job->thread}};
    pairTrace[pairTraceCount++] = record;
}
LRESULT PairTraceControl(const ReaCommand& command) {
    std::lock_guard<std::mutex> lock(pairTraceMutex);
    if (command.operation == REA_PAIR_TRACE_CONFIG) {
        if (command.flags > 1) return 0;
        pairTraceEnabled = command.flags == 1;
        if (pairTraceEnabled) { pairTraceCount = 0; pairTraceOverflow = false; }
        return 1;
    }
    if (pairTraceEnabled) return 0; // Freeze before reading a coherent snapshot.
    if (command.flags == 0) return 1 | (pairTraceCount << 8) | (pairTraceOverflow ? 0x10000 : 0);
    if (command.flags > 14 || command.vkey >= pairTraceCount) return 0;
    return 1 | (static_cast<std::uint64_t>(pairTrace[command.vkey].fields[command.flags - 1]) << 1);
}
bool OwnToken(ULONG_PTR token) { return (token & 0xffffffff00000000ULL) == 0x5245410000000000ULL; }

#define ORIGINAL(name) decltype(&::name) original##name = nullptr
ORIGINAL(GetCursorPos); ORIGINAL(GetPhysicalCursorPos); ORIGINAL(SetCursorPos); ORIGINAL(SetPhysicalCursorPos);
ORIGINAL(GetMessagePos); ORIGINAL(GetKeyState); ORIGINAL(GetAsyncKeyState); ORIGINAL(GetKeyboardState); ORIGINAL(SetKeyboardState);
ORIGINAL(GetFocus); ORIGINAL(SetFocus); ORIGINAL(GetActiveWindow); ORIGINAL(SetActiveWindow); ORIGINAL(GetForegroundWindow); ORIGINAL(SetForegroundWindow);
ORIGINAL(GetCapture); ORIGINAL(SetCapture); ORIGINAL(ReleaseCapture);
ORIGINAL(RegisterRawInputDevices); ORIGINAL(GetRawInputData); ORIGINAL(GetRawInputDeviceList);
ORIGINAL(GetRawInputDeviceInfoW); ORIGINAL(GetRawInputDeviceInfoA); ORIGINAL(DefWindowProcW); ORIGINAL(DefWindowProcA);
ORIGINAL(GetRawInputBuffer); ORIGINAL(GetMessageW); ORIGINAL(GetMessageA); ORIGINAL(PeekMessageW); ORIGINAL(PeekMessageA); ORIGINAL(DispatchMessageW); ORIGINAL(DispatchMessageA);
ORIGINAL(TranslateMessage); ORIGINAL(TranslateAcceleratorW); ORIGINAL(TranslateAcceleratorA); ORIGINAL(AttachThreadInput);
ORIGINAL(EnumWindows);
ORIGINAL(SetWindowPos); ORIGINAL(DeferWindowPos); ORIGINAL(BringWindowToTop);
ORIGINAL(ShowWindow); ORIGINAL(ShowWindowAsync); ORIGINAL(SwitchToThisWindow);
#undef ORIGINAL

bool Active() { return enabled.load(std::memory_order_acquire) && ownerHandle && WaitForSingleObject(ownerHandle, 0) == WAIT_TIMEOUT; }
HWND Root() { return reinterpret_cast<HWND>(configuration.root); }
bool InRoot(HWND hwnd) { return hwnd && (hwnd == Root() || IsChild(Root(), hwnd)); }
bool InProcess(HWND hwnd) { DWORD pid = 0; return hwnd && GetWindowThreadProcessId(hwnd, &pid) && pid == GetCurrentProcessId(); }
bool CurrentThreadOwns(HWND hwnd) { return hwnd && GetWindowThreadProcessId(hwnd, nullptr) == GetCurrentThreadId(); }

// Test seams replace only OS module readers, never the production ownership checks.
decltype(&::GetModuleFileNameW) rawFilterModulePath = GetModuleFileNameW;
decltype(&::GetModuleHandleW) rawFilterModuleLookup = GetModuleHandleW;

bool IsTargetTreeWindow(HWND hwnd) {
    HWND root = Root();
    if (!hwnd || !root || !IsWindow(hwnd)) return false;
    if (hwnd == root || IsChild(root, hwnd)) return true;
    if (!InProcess(hwnd)) return false;
    HWND top = GetAncestor(hwnd, GA_ROOT);
    if (!top) top = hwnd;
    if (top == root) return true;
    HWND owner = top;
    for (int depth = 0; depth < 32 && owner; ++depth) {
        owner = GetWindow(owner, GW_OWNER);
        if (owner == root) return true;
    }
    return false;
}
HWND RealForegroundWindow() {
    return originalGetForegroundWindow ? originalGetForegroundWindow() : GetForegroundWindow();
}
BOOL RealCursorPos(LPPOINT pt) {
    return originalGetCursorPos ? originalGetCursorPos(pt) : GetCursorPos(pt);
}
SHORT RealAsyncKeyState(int vkey) {
    return originalGetAsyncKeyState ? originalGetAsyncKeyState(vkey) : GetAsyncKeyState(vkey);
}
BOOL RealSetWindowPos(HWND hwnd, HWND after, int x, int y, int cx, int cy, UINT flags) {
    return originalSetWindowPos ? originalSetWindowPos(hwnd, after, x, y, cx, cy, flags)
                                : SetWindowPos(hwnd, after, x, y, cx, cy, flags);
}
bool IsTopLevelTargetWindow(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd) || !IsTargetTreeWindow(hwnd)) return false;
    return (GetWindowLongPtrW(hwnd, GWL_STYLE) & WS_CHILD) == 0;
}
bool IsShellSwitcherWindow(HWND hwnd) {
    if (!hwnd || !IsWindow(hwnd)) return false;
    wchar_t cls[128]{};
    if (GetClassNameW(hwnd, cls, 128) <= 0) return false;
    return wcscmp(cls, L"Shell_TrayWnd") == 0
        || wcscmp(cls, L"Shell_SecondaryTrayWnd") == 0
        || wcscmp(cls, L"TaskListThumbnailWnd") == 0
        || wcscmp(cls, L"XamlExplorerHostIslandWindow") == 0
        || wcscmp(cls, L"ForegroundStaging") == 0
        || wcscmp(cls, L"MultitaskingViewFrame") == 0
        || wcscmp(cls, L"TaskSwitcherWnd") == 0
        || wcscmp(cls, L"NotifyIconOverflowWindow") == 0
        || wcscmp(cls, L"#32768") == 0;
}
bool IsWindowAbove(HWND candidate, HWND reference) {
    if (!candidate || !reference || candidate == reference) return false;
    HWND cur = GetWindow(reference, GW_HWNDPREV);
    for (int steps = 0; cur && steps < 2048; ++steps) {
        if (cur == candidate) return true;
        cur = GetWindow(cur, GW_HWNDPREV);
    }
    return false;
}
bool IsUserInspectingTarget(HWND hwnd) {
    HWND realFg = RealForegroundWindow();
    if (realFg && IsTargetTreeWindow(realFg)) return true;
    LASTINPUTINFO lii{}; lii.cbSize = sizeof(lii);
    if (!GetLastInputInfo(&lii)) return false;
    DWORD elapsedMs = GetTickCount() - lii.dwTime;
    if (elapsedMs > 700u) return false;
    if (IsShellSwitcherWindow(realFg)) return true;
    if ((RealAsyncKeyState(VK_MENU) & 0x8000) != 0
        || (RealAsyncKeyState(VK_LWIN) & 0x8000) != 0
        || (RealAsyncKeyState(VK_RWIN) & 0x8000) != 0) return true;
    POINT pt{};
    if (RealCursorPos(&pt)) {
        HWND under = WindowFromPoint(pt);
        if (under) {
            HWND rootUnder = GetAncestor(under, GA_ROOT);
            if (!rootUnder) rootUnder = under;
            if (IsShellSwitcherWindow(rootUnder)) return true;
            bool mouseDown = (RealAsyncKeyState(VK_LBUTTON) & 0x8000) != 0
                || (RealAsyncKeyState(VK_RBUTTON) & 0x8000) != 0
                || (RealAsyncKeyState(VK_MBUTTON) & 0x8000) != 0;
            if (mouseDown && (rootUnder == Root() || rootUnder == hwnd)) return true;
        }
    }
    return false;
}
HWND ComputeBackgroundInsertAfter(HWND hwnd) {
    HWND root = Root();
    HWND realFg = RealForegroundWindow();
    if (hwnd == root) return HWND_BOTTOM;
    if (root && IsWindow(root)) {
        HWND prev = GetWindow(root, GW_HWNDPREV);
        for (int steps = 0; prev && steps < 256; ++steps) {
            if (prev != hwnd && !IsTargetTreeWindow(prev)) {
                bool prevTopmost = (GetWindowLongPtrW(prev, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;
                if (!prevTopmost && (!realFg || !IsWindowAbove(prev, realFg))) return prev;
                break;
            }
            prev = GetWindow(prev, GW_HWNDPREV);
        }
    }
    if (realFg && IsWindow(realFg) && !IsTargetTreeWindow(realFg)
        && (GetWindowLongPtrW(realFg, GWL_EXSTYLE) & WS_EX_TOPMOST) == 0) {
        return realFg;
    }
    return HWND_BOTTOM;
}
bool WouldRaiseAboveForeground(HWND after, HWND realFg) {
    if (after == HWND_BOTTOM) return false;
    if (after == HWND_TOP || after == HWND_TOPMOST || after == HWND_NOTOPMOST) return true;
    if (!realFg || !IsWindow(realFg)) return false;
    if (after == realFg) return false;
    return IsWindowAbove(after, realFg);
}
void SanitizeBackgroundWindowPos(HWND hwnd, HWND& after, UINT& flags) {
    flags |= SWP_NOACTIVATE;
    if (flags & SWP_HIDEWINDOW) return;
    HWND realFg = RealForegroundWindow();
    bool showing = (flags & SWP_SHOWWINDOW) != 0 && !IsWindowVisible(hwnd);
    bool root = (hwnd == Root());
    if (showing && (flags & SWP_NOZORDER)) {
        flags &= ~SWP_NOZORDER;
        after = ComputeBackgroundInsertAfter(hwnd);
        return;
    }
    if (!(flags & SWP_NOZORDER)) {
        if (WouldRaiseAboveForeground(after, realFg)) {
            if (root && !showing && !(realFg && IsWindowAbove(hwnd, realFg))) {
                flags |= SWP_NOZORDER;
            } else {
                after = ComputeBackgroundInsertAfter(hwnd);
            }
        }
    } else if (root && realFg && IsWindowAbove(hwnd, realFg)) {
        flags &= ~SWP_NOZORDER;
        after = HWND_BOTTOM;
    }
}
bool IsLegacyMouseMessage(UINT message) {
    return (message >= WM_MOUSEFIRST && message <= WM_MOUSELAST) || message == WM_MOUSEHOVER || message == WM_MOUSELEAVE;
}
bool IsMouseActivateMessage(UINT message) { return message == WM_MOUSEACTIVATE; }
bool IsTranslatedCharMessage(UINT message) {
    return message == WM_CHAR || message == WM_DEADCHAR || message == WM_SYSCHAR || message == WM_SYSDEADCHAR;
}
bool IsLegacyKeyMessage(UINT message) {
    return message == WM_KEYDOWN || message == WM_KEYUP || message == WM_SYSKEYDOWN || message == WM_SYSKEYUP
        || IsTranslatedCharMessage(message) || message == WM_UNICHAR || message == WM_IME_CHAR;
}
bool DirectInputLoaded() {
    return rawFilterModuleLookup(L"dinput8.dll") != nullptr || rawFilterModuleLookup(L"dinput.dll") != nullptr;
}

struct OwnDispatchFrame {
    OwnDispatchFrame* previous = nullptr;
    bool isOwn = false;
    HWND dispatchHwnd = nullptr;
    UINT message = 0;
    WPARAM wParam = 0;
    LPARAM lParam = 0;
    bool consumedBySubclass = false;
    OwnDispatchFrame(bool own, HWND hwnd, UINT msg = 0, WPARAM wp = 0, LPARAM lp = 0)
        : isOwn(own), dispatchHwnd(hwnd), message(msg), wParam(wp), lParam(lp) {}
};
thread_local OwnDispatchFrame* ownDispatchHead = nullptr;
struct OwnDispatchScope {
    OwnDispatchFrame frame;
    explicit OwnDispatchScope(bool own, HWND hwnd, UINT msg = 0, WPARAM wp = 0, LPARAM lp = 0)
        : frame(own, hwnd, msg, wp, lp) {
        frame.previous = ownDispatchHead; ownDispatchHead = &frame;
    }
    ~OwnDispatchScope() { ownDispatchHead = frame.previous; }
};

struct TranslatedOwnChar { HWND hwnd; LPARAM lParam; ULONG_PTR generation; ULONGLONG expiresAt; };
struct RemovedOwnChar { HWND hwnd; UINT message; WPARAM wParam; LPARAM lParam; ULONG_PTR generation; };
thread_local std::deque<TranslatedOwnChar> pendingOwnTranslatedChars;
thread_local std::deque<RemovedOwnChar> removedOwnChars;
thread_local std::deque<std::vector<BYTE>> keptHidBufferPackets;

std::shared_ptr<RawFilterState> RawFilterSnapshot() {
    std::lock_guard<std::mutex> lock(stateMutex); return rawFilter;
}
bool RawFilterIdentity(const std::shared_ptr<RawFilterState>& filter) {
    DWORD pid = 0;
    return filter && filter->root == Root() && GetWindowThreadProcessId(filter->root, &pid) == filter->thread
        && pid == GetCurrentProcessId() && GetPropW(filter->root, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(filter->generation);
}
bool RawFilterEffective(const std::shared_ptr<RawFilterState>& filter) {
    return filter && filter->armed.load() && filter->installed.load() && !filter->faulted.load() && Active()
        && filter->stop && WaitForSingleObject(filter->stop, 0) == WAIT_TIMEOUT && RawFilterIdentity(filter);
}
void RecordTranslatedOwnChar(HWND hwnd, LPARAM lParam) {
    auto filter = RawFilterSnapshot();
    ULONG_PTR generation = filter ? filter->generation : 0;
    ULONGLONG now = GetTickCount64();
    while (!pendingOwnTranslatedChars.empty() && (pendingOwnTranslatedChars.front().expiresAt <= now || pendingOwnTranslatedChars.size() >= 64))
        pendingOwnTranslatedChars.pop_front();
    pendingOwnTranslatedChars.push_back({hwnd, lParam, generation, now + 2000});
}
bool MatchOwnTranslatedChar(const MSG* message, bool remove, ULONG_PTR generation) {
    if (!message || !IsTranslatedCharMessage(message->message)) return false;
    ULONGLONG now = GetTickCount64();
    for (auto it = pendingOwnTranslatedChars.begin(); it != pendingOwnTranslatedChars.end();) {
        if (it->expiresAt <= now || (generation != 0 && it->generation != generation)) { it = pendingOwnTranslatedChars.erase(it); continue; }
        if (it->hwnd == message->hwnd && it->lParam == message->lParam) {
            if (remove) {
                if (removedOwnChars.size() >= 64) removedOwnChars.pop_front();
                removedOwnChars.push_back({message->hwnd, message->message, message->wParam, message->lParam, it->generation});
                pendingOwnTranslatedChars.erase(it);
            }
            return true;
        }
        ++it;
    }
    return false;
}
bool HasRemovedOwnChar(const MSG* message) {
    if (!message || !IsTranslatedCharMessage(message->message)) return false;
    for (const auto& entry : removedOwnChars) {
        if (entry.hwnd == message->hwnd && entry.message == message->message && entry.wParam == message->wParam && entry.lParam == message->lParam) return true;
    }
    return false;
}
bool ConsumeRemovedOwnChar(const MSG* message) {
    if (!message || !IsTranslatedCharMessage(message->message)) return false;
    for (auto it = removedOwnChars.begin(); it != removedOwnChars.end(); ++it) {
        if (it->hwnd == message->hwnd && it->message == message->message && it->wParam == message->wParam && it->lParam == message->lParam) {
            removedOwnChars.erase(it); return true;
        }
    }
    return false;
}
bool MatchesExactMsg(const MSG* a, const MSG& b) {
    return a && a->hwnd == b.hwnd && a->message == b.message && a->wParam == b.wParam && a->lParam == b.lParam && a->time == b.time;
}
bool IsOwnQueuedMessage(const MSG* message) {
    if (!message || !Active()) return false;
    std::lock_guard<std::mutex> lock(stateMutex);
    auto job = currentInput;
    if (!job || job->cancelled || job->thread != GetCurrentThreadId()) return false;
    if (job->delivered && MatchesExactMsg(message, job->message)) return true;
    if (job->hasTrailingMessage && job->trailingDelivered && MatchesExactMsg(message, job->trailingMessage)) return true;
    return false;
}
bool MatchesCurrentOwnDispatch(HWND hwnd, UINT message, WPARAM wp, LPARAM lp, bool consume) {
    if (!ownDispatchHead || !ownDispatchHead->isOwn) return false;
    if (!ownDispatchHead->consumedBySubclass
        && ownDispatchHead->dispatchHwnd == hwnd && ownDispatchHead->message == message
        && ownDispatchHead->wParam == wp && ownDispatchHead->lParam == lp) {
        if (consume) ownDispatchHead->consumedBySubclass = true;
        return true;
    }
    // Allow synchronous intra-thread forwarding inside our own synthetic dispatch (e.g., Chromium
    // LegacyRenderWidgetHostHWND::OnKeyboardRange/OnMouseRange -> SendMessage(GetParent(), ...)).
    // Nested physical message pumps push OwnDispatchScope(false, ...), and cross-thread SendMessage sets ISMEX_SEND.
    if (IsTargetTreeWindow(hwnd) && (InSendMessageEx(nullptr) & ISMEX_SEND) == 0) {
        bool ownIsKey = IsLegacyKeyMessage(ownDispatchHead->message);
        bool ownIsMouse = IsLegacyMouseMessage(ownDispatchHead->message) || IsMouseActivateMessage(ownDispatchHead->message);
        if (ownIsKey && IsLegacyKeyMessage(message)) return true;
        if (ownIsMouse && (IsLegacyMouseMessage(message) || IsMouseActivateMessage(message))) return true;
    }
    return false;
}
bool InTargetRawContext(const std::shared_ptr<RawFilterState>& filter) {
    if (ownDispatchHead && ownDispatchHead->dispatchHwnd) return IsTargetTreeWindow(ownDispatchHead->dispatchHwnd);
    if (filter && GetCurrentThreadId() == filter->thread) return true;
    GUITHREADINFO info{}; info.cbSize = sizeof(info);
    if (GetGUIThreadInfo(GetCurrentThreadId(), &info)) {
        for (HWND hwnd : {info.hwndActive, info.hwndFocus, info.hwndCapture}) {
            if (IsTargetTreeWindow(hwnd)) return true;
        }
    }
    return false;
}
bool FaultRawFilterHeader(const std::shared_ptr<RawFilterState>& filter) {
    if (filter) {
        ++filter->headerErrors; filter->faulted.store(true); filter->armed.store(false);
        filter->unsupportedReason.store(RAW_REASON_HEADER_FAULT);
        if (filter->stop) SetEvent(filter->stop);
    }
    rawFilterReason.store(RAW_REASON_HEADER_FAULT);
    inputQueueFailed.store(true);
    return false;
}
bool DropPhysicalRawMessage(const std::shared_ptr<RawFilterState>& filter, HWND hwnd, WPARAM wp, LPARAM lp, bool callDefProc) {
    RAWINPUTHEADER header{}; UINT size = sizeof(header);
    UINT read = originalGetRawInputData(reinterpret_cast<HRAWINPUT>(lp), RID_HEADER, &header, &size, sizeof(header));
    UINT minimum = sizeof(RAWINPUTHEADER) + (header.dwType == RIM_TYPEMOUSE ? sizeof(RAWMOUSE) : sizeof(RAWKEYBOARD));
    if (read != sizeof(header) || size != sizeof(header) || header.dwSize < sizeof(header) || header.dwType > RIM_TYPEHID
        || ((header.dwType == RIM_TYPEMOUSE || header.dwType == RIM_TYPEKEYBOARD) && (header.dwSize < minimum || header.dwSize > sizeof(RAWINPUT)))) {
        FaultRawFilterHeader(filter); return false;
    }
    if ((header.dwType == RIM_TYPEMOUSE || header.dwType == RIM_TYPEKEYBOARD) && RawFilterEffective(filter)) {
        if (header.dwType == RIM_TYPEMOUSE) ++filter->mouseDrops; else ++filter->keyboardDrops;
        if (callDefProc && GET_RAWINPUT_CODE_WPARAM(wp) == RIM_INPUT) originalDefWindowProcW(hwnd, WM_INPUT, wp, lp);
        return true;
    }
    return false;
}
void TrackSubclassedWindow(const std::shared_ptr<RawFilterState>& filter, HWND hwnd) {
    std::lock_guard<std::mutex> lock(filter->subclassMutex);
    if (std::find(filter->subclassedWindows.begin(), filter->subclassedWindows.end(), hwnd) == filter->subclassedWindows.end())
        filter->subclassedWindows.push_back(hwnd);
}
void UntrackSubclassedWindow(const std::shared_ptr<RawFilterState>& filter, HWND hwnd) {
    if (!filter) return;
    std::lock_guard<std::mutex> lock(filter->subclassMutex);
    filter->subclassedWindows.erase(std::remove(filter->subclassedWindows.begin(), filter->subclassedWindows.end(), hwnd), filter->subclassedWindows.end());
}
bool InstallWindowSubclassForFilter(const std::shared_ptr<RawFilterState>& filter, HWND hwnd) {
    if (!filter || !IsWindow(hwnd) || !CurrentThreadOwns(hwnd)) return false;
    if (GetPropW(hwnd, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(filter->generation)) return true;
    if (!SetPropW(hwnd, REA_RAW_FILTER_GENERATION, reinterpret_cast<HANDLE>(filter->generation))) return false;
    if (!SetWindowSubclass(hwnd, RawFilterSubclass, rawFilterSubclassId, filter->generation)) {
        if (GetPropW(hwnd, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(filter->generation)) RemovePropW(hwnd, REA_RAW_FILTER_GENERATION);
        return false;
    }
    TrackSubclassedWindow(filter, hwnd);
    return true;
}
void RemoveWindowSubclassForFilter(HWND hwnd, ULONG_PTR generation) {
    if (GetPropW(hwnd, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(generation)) RemovePropW(hwnd, REA_RAW_FILTER_GENERATION);
    RemoveWindowSubclass(hwnd, RawFilterSubclass, rawFilterSubclassId);
}
BOOL CALLBACK EnumChildInstallSubclass(HWND child, LPARAM param) {
    auto* filter = reinterpret_cast<RawFilterState*>(param);
    if (filter && IsWindow(child) && GetWindowThreadProcessId(child, nullptr) == filter->thread) {
        auto owned = RawFilterSnapshot();
        if (owned.get() == filter) InstallWindowSubclassForFilter(owned, child);
    }
    return TRUE;
}
BOOL CALLBACK EnumThreadInstallSubclass(HWND window, LPARAM param) {
    auto* filter = reinterpret_cast<RawFilterState*>(param);
    if (filter && IsWindow(window) && IsTargetTreeWindow(window) && GetWindowThreadProcessId(window, nullptr) == filter->thread) {
        auto owned = RawFilterSnapshot();
        if (owned.get() == filter) {
            InstallWindowSubclassForFilter(owned, window);
            EnumChildWindows(window, EnumChildInstallSubclass, param);
        }
    }
    return TRUE;
}
std::uint32_t EvaluateRawFilterReason(const std::shared_ptr<RawFilterState>& filter) {
    if (filter && filter->faulted.load()) return RAW_REASON_HEADER_FAULT;
    if (inputQueueFailed.load() || keyboardRestoreFailed.load()) return RAW_REASON_INPUT_QUEUE_FAILED;
    if (DirectInputLoaded()) return RAW_REASON_DIRECTINPUT;
    std::uint32_t reason = rawFilterReason.load();
    if (reason == RAW_REASON_NONE && filter) reason = filter->unsupportedReason.load();
    return reason;
}
void DisarmRawFilter() {
    auto filter = RawFilterSnapshot();
    if (filter) { filter->armed.store(false); if (filter->stop) SetEvent(filter->stop); }
    pendingOwnTranslatedChars.clear();
    removedOwnChars.clear();
    keptHidBufferPackets.clear();
    std::lock_guard<std::mutex> lock(stateMutex);
    if (rawFilterJob) { rawFilterJob->cancelled.store(true); SetEvent(rawFilterJob->done); rawFilterJob.reset(); }
}
LRESULT CALLBACK RawFilterSubclass(HWND hwnd, UINT message, WPARAM wp, LPARAM lp, UINT_PTR, DWORD_PTR generation) {
    auto filter = RawFilterSnapshot();
    DWORD currentTid = GetCurrentThreadId();
    bool generationMatch = GetPropW(hwnd, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(generation);
    bool matches = filter && filter->generation == generation && IsTargetTreeWindow(hwnd)
        && generationMatch && GetWindowThreadProcessId(hwnd, nullptr) == currentTid;
    if (message == WM_NCDESTROY) {
        if (matches && hwnd == filter->root) {
            filter->armed.store(false); filter->installed.store(false);
            if (filter->stop) SetEvent(filter->stop);
        }
        UntrackSubclassedWindow(filter, hwnd);
        RemoveWindowSubclassForFilter(hwnd, generation);
        return DefSubclassProc(hwnd, message, wp, lp);
    }
    if (!filter || filter->generation != generation || !filter->installed.load()) {
        UntrackSubclassedWindow(filter, hwnd);
        RemoveWindowSubclassForFilter(hwnd, generation);
        return DefSubclassProc(hwnd, message, wp, lp);
    }
    if (matches && RawFilterEffective(filter)) {
        if (message == WM_INPUT) {
            bool own = false;
            {
                std::lock_guard<std::mutex> lock(stateMutex);
                auto found = packets.find(static_cast<ULONG_PTR>(lp));
                own = found != packets.end() && found->second->target == hwnd && found->second->thread == currentTid;
            }
            if (own) {
                if (!MatchesCurrentOwnDispatch(hwnd, message, wp, lp, true)) ++filter->syntheticDeliveries;
            } else if (DropPhysicalRawMessage(filter, hwnd, wp, lp, true)) {
                return 0;
            }
        } else if (IsMouseActivateMessage(message)) {
            if (LOWORD(lp) == HTCLIENT && !MatchesCurrentOwnDispatch(hwnd, message, wp, lp, true)) {
                ++filter->clientMouseDrops;
                return MA_NOACTIVATEANDEAT;
            }
        } else if (IsLegacyMouseMessage(message)) {
            if (!MatchesCurrentOwnDispatch(hwnd, message, wp, lp, true)) {
                ++filter->clientMouseDrops;
                return 0;
            }
        } else if (IsLegacyKeyMessage(message)) {
            if (!MatchesCurrentOwnDispatch(hwnd, message, wp, lp, true)) {
                ++filter->clientKeyDrops;
                return 0;
            }
        } else if (message == WM_WINDOWPOSCHANGING && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) {
            LRESULT res = DefSubclassProc(hwnd, message, wp, lp);
            auto* pos = reinterpret_cast<WINDOWPOS*>(lp);
            if (pos) SanitizeBackgroundWindowPos(hwnd, pos->hwndInsertAfter, pos->flags);
            return res;
        } else if (virtualActivationDepth.load(std::memory_order_acquire) == 0) {
            if (message == WM_ACTIVATE && LOWORD(wp) == WA_INACTIVE) {
                return 0;
            } else if (message == WM_NCACTIVATE && wp == FALSE) {
                return TRUE;
            } else if (message == WM_ACTIVATEAPP && wp == FALSE) {
                return 0;
            } else if (message == WM_KILLFOCUS) {
                HWND gaining = reinterpret_cast<HWND>(wp);
                if (!gaining || !IsTargetTreeWindow(gaining)) return 0;
            }
        }
    }
    return DefSubclassProc(hwnd, message, wp, lp);
}

bool CanArmRawFilterTarget(HWND hwnd, std::uint32_t& reasonOut) {
    if (!hwnd || !Active() || hwnd != Root() || !InProcess(hwnd) || !IsWindow(hwnd) || GetAncestor(hwnd, GA_ROOT) != hwnd) {
        reasonOut = RAW_REASON_UNHOOKABLE_PATH; return false;
    }
    if (inputQueueFailed.load() || keyboardRestoreFailed.load()) {
        reasonOut = RAW_REASON_INPUT_QUEUE_FAILED; return false;
    }
    if (DirectInputLoaded()) {
        reasonOut = RAW_REASON_DIRECTINPUT; return false;
    }
    reasonOut = RAW_REASON_NONE; return true;
}
void PumpRawFilterJob() {
    std::shared_ptr<RawFilterJob> job;
    {
        std::lock_guard<std::mutex> lock(stateMutex);
        if (!rawFilterJob || rawFilterJob->filter->thread != GetCurrentThreadId()) return;
        job = rawFilterJob; rawFilterJob.reset();
    }
    auto filter = job->filter;
    bool success = false;
    if (!job->install) {
        if (!filter->installed.load() || !IsWindow(filter->root)) success = true;
        else {
            std::vector<HWND> windows;
            {
                std::lock_guard<std::mutex> lock(filter->subclassMutex);
                windows = filter->subclassedWindows;
            }
            if (std::find(windows.begin(), windows.end(), filter->root) == windows.end()) windows.push_back(filter->root);
            DWORD currentTid = GetCurrentThreadId();
            bool rootRemoved = true;
            std::vector<HWND> remaining;
            for (HWND hwnd : windows) {
                if (!IsWindow(hwnd)) continue;
                if (GetWindowThreadProcessId(hwnd, nullptr) == currentTid) {
                    bool removed = true;
                    if (GetPropW(hwnd, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(filter->generation))
                        removed = RemoveWindowSubclass(hwnd, RawFilterSubclass, rawFilterSubclassId) != FALSE;
                    if (removed) {
                        if (GetPropW(hwnd, REA_RAW_FILTER_GENERATION) == reinterpret_cast<HANDLE>(filter->generation))
                            RemovePropW(hwnd, REA_RAW_FILTER_GENERATION);
                    } else {
                        remaining.push_back(hwnd);
                        if (hwnd == filter->root) rootRemoved = false;
                    }
                } else {
                    PostMessageW(hwnd, WM_NULL, 0, 0);
                }
            }
            {
                std::lock_guard<std::mutex> lock(filter->subclassMutex);
                filter->subclassedWindows.swap(remaining);
            }
            success = rootRemoved;
        }
        if (success) filter->installed.store(false);
    } else {
        std::uint32_t reason = RAW_REASON_NONE;
        if (!job->cancelled.load() && CanArmRawFilterTarget(filter->root, reason)
            && filter->thread == GetWindowThreadProcessId(filter->root, nullptr)
            && filter->stop && WaitForSingleObject(filter->stop, 0) == WAIT_TIMEOUT) {
            if (InstallWindowSubclassForFilter(filter, filter->root)) {
                filter->installed.store(true);
                EnumThreadWindows(filter->thread, EnumThreadInstallSubclass, reinterpret_cast<LPARAM>(filter.get()));
                EnumChildWindows(filter->root, EnumChildInstallSubclass, reinterpret_cast<LPARAM>(filter.get()));
                if (!job->cancelled.load() && Active() && CanArmRawFilterTarget(filter->root, reason)
                    && WaitForSingleObject(filter->stop, 0) == WAIT_TIMEOUT && RawFilterIdentity(filter)) {
                    filter->armed.store(true);
                    filter->unsupportedReason.store(RAW_REASON_NONE);
                    rawFilterReason.store(RAW_REASON_NONE);
                    success = true;
                } else {
                    filter->armed.store(false);
                    filter->installed.store(false);
                    std::vector<HWND> windows;
                    {
                        std::lock_guard<std::mutex> lock(filter->subclassMutex);
                        windows.swap(filter->subclassedWindows);
                    }
                    for (HWND hwnd : windows) RemoveWindowSubclassForFilter(hwnd, filter->generation);
                    RemoveWindowSubclassForFilter(filter->root, filter->generation);
                }
            }
            if (!success && reason == RAW_REASON_NONE) reason = RAW_REASON_UNSUPPORTED_PUMP;
        } else if (reason == RAW_REASON_NONE) {
            reason = (filter->stop && WaitForSingleObject(filter->stop, 0) != WAIT_TIMEOUT) ? RAW_REASON_STOP_SIGNALED : RAW_REASON_UNSUPPORTED_PUMP;
        }
        if (!success && reason != RAW_REASON_NONE) {
            filter->unsupportedReason.store(reason);
            rawFilterReason.store(reason);
        }
    }
    job->succeeded.store(success); SetEvent(job->done);
}
bool RunRawFilterJob(const std::shared_ptr<RawFilterState>& filter, bool install) {
    auto job = std::make_shared<RawFilterJob>(); job->filter = filter; job->install = install;
    if (!job->done) return false;
    {
        std::lock_guard<std::mutex> lock(stateMutex);
        if (rawFilterJob) return false;
        rawFilterJob = job;
    }
    bool posted = PostMessageW(filter->root, inputNotice, 0, static_cast<LPARAM>(0x5245410000000000ULL)) != FALSE;
    if (filter->thread == GetCurrentThreadId()) PumpRawFilterJob();
    bool success = posted && WaitForSingleObject(job->done, 250) == WAIT_OBJECT_0 && job->succeeded.load();
    if (!success) {
        if (install && rawFilterReason.load() == RAW_REASON_NONE) {
            std::uint32_t reason = !posted ? RAW_REASON_UNHOOKABLE_PATH : RAW_REASON_UNSUPPORTED_PUMP;
            filter->unsupportedReason.store(reason);
            rawFilterReason.store(reason);
        }
        job->cancelled.store(true); filter->armed.store(false); if (filter->stop) SetEvent(filter->stop);
        std::lock_guard<std::mutex> lock(stateMutex);
        if (rawFilterJob == job) rawFilterJob.reset();
    }
    return success;
}
bool ConfigureRawFilter(bool enable) {
    auto previous = RawFilterSnapshot();
    if (!enable) DisarmRawFilter();
    else if (previous && previous->armed.load()) return false;
    if (previous && previous->installed.load() && !RunRawFilterJob(previous, false)) return !enable;
    if (!enable) return true;
    std::uint32_t reason = RAW_REASON_NONE;
    if (!CanArmRawFilterTarget(Root(), reason)) {
        rawFilterReason.store(reason);
        return false;
    }
    auto filter = std::make_shared<RawFilterState>(); filter->root = Root(); filter->thread = GetWindowThreadProcessId(filter->root, nullptr);
    filter->generation = ++rawFilterGeneration;
    std::wstring stopName = L"Local\\REA.RawFilter.Stop."; stopName += configuration.nonce;
    filter->stop = OpenEventW(SYNCHRONIZE | EVENT_MODIFY_STATE, FALSE, stopName.c_str());
    if (!filter->stop || WaitForSingleObject(filter->stop, 0) != WAIT_TIMEOUT) {
        reason = RAW_REASON_STOP_SIGNALED;
        filter->unsupportedReason.store(reason); rawFilterReason.store(reason);
        return false;
    }
    rawFilterReason.store(RAW_REASON_NONE);
    { std::lock_guard<std::mutex> lock(stateMutex); rawFilter = filter; }
    return RunRawFilterJob(filter, true) && RawFilterEffective(filter);
}
LRESULT RawFilterQuery(UINT field) {
    auto filter = RawFilterSnapshot();
    if (field == 0) {
        bool eff = RawFilterEffective(filter);
        bool inst = filter && filter->installed.load();
        bool fault = filter && filter->faulted.load();
        std::uint32_t reason = EvaluateRawFilterReason(filter);
        bool directInput = DirectInputLoaded();
        bool supported = !directInput && !fault && !inputQueueFailed.load() && !keyboardRestoreFailed.load()
            && reason != RAW_REASON_UNSUPPORTED_PUMP && reason != RAW_REASON_UNHOOKABLE_PATH;
        return static_cast<LRESULT>(1
            | (eff ? 2 : 0)
            | (inst ? 4 : 0)
            | (fault ? 8 : 0)
            | (supported ? 16 : 0)
            | (directInput ? 32 : 0)
            | (eff ? (64 | 128 | 256) : 0)
            | (static_cast<LRESULT>(reason & 0xf) << 12));
    }
    if (field > 7) return 0;
    std::uint64_t count = 0;
    if (filter) {
        if (field == 1) count = filter->mouseDrops.load();
        else if (field == 2) count = filter->keyboardDrops.load();
        else if (field == 3) count = filter->headerErrors.load();
        else if (field == 4) count = filter->clientMouseDrops.load();
        else if (field == 5) count = filter->clientKeyDrops.load();
        else if (field == 6) count = filter->syntheticDeliveries.load();
        else if (field == 7) {
            std::lock_guard<std::mutex> lock(filter->subclassMutex);
            count = filter->subclassedWindows.size();
        }
    }
    return static_cast<LRESULT>(1 | (count << 1));
}

BOOL ReadCursor(LPPOINT out) {
    if (!out) { SetLastError(ERROR_NOACCESS); return FALSE; }
    std::lock_guard<std::mutex> lock(stateMutex); *out = cursor; return TRUE;
}
BOOL WINAPI HookGetCursorPos(LPPOINT out) { return Active() ? ReadCursor(out) : originalGetCursorPos(out); }
BOOL WINAPI HookGetPhysicalCursorPos(LPPOINT out) { return Active() ? ReadCursor(out) : originalGetPhysicalCursorPos(out); }
BOOL SetPrivateCursor(int x, int y) {
    POINT p{x, y}; RECT client{};
    if (!ScreenToClient(Root(), &p) || !GetClientRect(Root(), &client) || !PtInRect(&client, p)) { SetLastError(ERROR_INVALID_PARAMETER); return FALSE; }
    std::lock_guard<std::mutex> lock(stateMutex); cursor = POINT{x, y}; return TRUE;
}
BOOL WINAPI HookSetCursorPos(int x, int y) { return Active() ? SetPrivateCursor(x, y) : originalSetCursorPos(x, y); }
BOOL WINAPI HookSetPhysicalCursorPos(int x, int y) { return Active() ? SetPrivateCursor(x, y) : originalSetPhysicalCursorPos(x, y); }
DWORD WINAPI HookGetMessagePos() {
    if (!Active()) return originalGetMessagePos();
    std::lock_guard<std::mutex> lock(stateMutex); return MAKELONG(static_cast<SHORT>(cursor.x), static_cast<SHORT>(cursor.y));
}
SHORT KeyBits(int key, bool async) {
    if (key < 0 || key > 255) return 0;
    std::lock_guard<std::mutex> lock(stateMutex);
    SHORT result = (keys[key] & 0x80 ? static_cast<SHORT>(0x8000) : 0) | (async ? pressed[key] : keys[key] & 1);
    if (async) pressed[key] = 0;
    return result;
}
SHORT WINAPI HookGetKeyState(int key) { return Active() ? KeyBits(key, false) : originalGetKeyState(key); }
SHORT WINAPI HookGetAsyncKeyState(int key) { return Active() ? KeyBits(key, true) : originalGetAsyncKeyState(key); }
BOOL WINAPI HookGetKeyboardState(PBYTE out) {
    if (!Active()) return originalGetKeyboardState(out);
    if (!out) { SetLastError(ERROR_NOACCESS); return FALSE; }
    std::lock_guard<std::mutex> lock(stateMutex); std::memcpy(out, keys, 256); return TRUE;
}
BOOL WINAPI HookSetKeyboardState(LPBYTE in) {
    if (!Active()) return originalSetKeyboardState(in);
    if (!in) { SetLastError(ERROR_NOACCESS); return FALSE; }
    std::lock_guard<std::mutex> lock(stateMutex); std::memcpy(keys, in, 256); return TRUE;
}
HWND WINAPI HookGetFocus() {
    if (!Active()) return originalGetFocus();
    std::lock_guard<std::mutex> lock(stateMutex); return CurrentThreadOwns(focusWindow) ? focusWindow : nullptr;
}
struct VirtualActivationGuard {
    VirtualActivationGuard() { virtualActivationDepth.fetch_add(1, std::memory_order_acq_rel); }
    ~VirtualActivationGuard() { virtualActivationDepth.fetch_sub(1, std::memory_order_acq_rel); }
};
void NudgeOcclusionAndRepaint(HWND root) {
    if (!root || !IsWindow(root)) return;
    // Notify WinEvent listeners (e.g., Chromium's NativeWindowOcclusionTrackerWin) to recompute
    // occlusion against HookEnumWindows without moving, resizing, changing Z-order, or activating.
    NotifyWinEvent(EVENT_OBJECT_LOCATIONCHANGE, root, OBJID_WINDOW, CHILDID_SELF);
    RealSetWindowPos(root, nullptr, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_ASYNCWINDOWPOS);
    RedrawWindow(root, nullptr, nullptr, RDW_INVALIDATE | RDW_ALLCHILDREN);
}
void SendVirtualActivation(bool activate, HWND root, HWND focusTarget) {
    if (!root || !IsWindow(root)) return;
    DWORD_PTR res = 0;
    constexpr UINT smtoFlags = SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT;
    VirtualActivationGuard guard;
    if (activate) {
        virtualActivated.store(true, std::memory_order_release);
        SendMessageTimeoutW(root, WM_ACTIVATEAPP, TRUE, 0, smtoFlags, 250, &res);
        SendMessageTimeoutW(root, WM_NCACTIVATE, TRUE, 0, smtoFlags, 250, &res);
        SendMessageTimeoutW(root, WM_ACTIVATE, MAKEWPARAM(WA_ACTIVE, FALSE), 0, smtoFlags, 250, &res);
        HWND target = (focusTarget && IsWindow(focusTarget) && IsTargetTreeWindow(focusTarget)) ? focusTarget : root;
        SendMessageTimeoutW(target, WM_SETFOCUS, 0, 0, smtoFlags, 250, &res);
    } else if (virtualActivated.exchange(false, std::memory_order_acq_rel)) {
        HWND realFg = originalGetForegroundWindow ? originalGetForegroundWindow() : GetForegroundWindow();
        if (realFg != root && !IsTargetTreeWindow(realFg)) {
            if (focusTarget && IsWindow(focusTarget) && IsTargetTreeWindow(focusTarget))
                SendMessageTimeoutW(focusTarget, WM_KILLFOCUS, 0, 0, smtoFlags, 250, &res);
            SendMessageTimeoutW(root, WM_ACTIVATE, MAKEWPARAM(WA_INACTIVE, FALSE), 0, smtoFlags, 250, &res);
            SendMessageTimeoutW(root, WM_NCACTIVATE, FALSE, 0, smtoFlags, 250, &res);
            SendMessageTimeoutW(root, WM_ACTIVATEAPP, FALSE, 0, smtoFlags, 250, &res);
        }
    }
}
BOOL WINAPI HookEnumWindows(WNDENUMPROC lpEnumFunc, LPARAM lParam) {
    if (!Active() || !lpEnumFunc) return originalEnumWindows(lpEnumFunc, lParam);
    struct EnumSnapshot { std::vector<HWND> own, other; };
    EnumSnapshot snap;
    snap.own.reserve(8);
    snap.other.reserve(128);
    auto collector = [](HWND hwnd, LPARAM param) -> BOOL {
        auto* s = reinterpret_cast<EnumSnapshot*>(param);
        if (IsTargetTreeWindow(hwnd)) s->own.push_back(hwnd);
        else s->other.push_back(hwnd);
        return TRUE;
    };
    if (!originalEnumWindows(collector, reinterpret_cast<LPARAM>(&snap))) return FALSE;
    for (HWND hwnd : snap.own) {
        if (!lpEnumFunc(hwnd, lParam)) return FALSE;
    }
    for (HWND hwnd : snap.other) {
        if (!lpEnumFunc(hwnd, lParam)) return FALSE;
    }
    return TRUE;
}
bool SetPrivateFocus(HWND hwnd, HWND& previous, bool force = false) {
    if (hwnd && !IsTargetTreeWindow(hwnd)) { SetLastError(ERROR_ACCESS_DENIED); return false; }
    { std::lock_guard<std::mutex> lock(stateMutex); previous = focusWindow; focusWindow = hwnd; }
    static thread_local bool notifying = false;
    if (!notifying && (force || previous != hwnd)) {
        notifying = true;
        DWORD_PTR result = 0;
        // Editors query focus again inside these callbacks; never hold stateMutex.
        bool ok = !previous || previous == hwnd || !IsWindow(previous) || SendMessageTimeoutW(previous, WM_KILLFOCUS, reinterpret_cast<WPARAM>(hwnd), 0, SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT, 250, &result);
        if (ok && hwnd) ok = SendMessageTimeoutW(hwnd, WM_SETFOCUS, reinterpret_cast<WPARAM>(previous == hwnd ? nullptr : previous), 0, SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT, 250, &result) != 0;
        notifying = false;
        if (!ok) { SetLastError(ERROR_TIMEOUT); return false; }
    }
    return true;
}
HWND WINAPI HookSetFocus(HWND hwnd) {
    if (!Active()) return originalSetFocus(hwnd);
    HWND previous = nullptr;
    if (!SetPrivateFocus(hwnd, previous)) return nullptr;
    return previous;
}
HWND WINAPI HookGetForegroundWindow() { return Active() ? Root() : originalGetForegroundWindow(); }
HWND WINAPI HookGetActiveWindow() { return Active() ? (CurrentThreadOwns(Root()) ? Root() : nullptr) : originalGetActiveWindow(); }
HWND WINAPI HookSetActiveWindow(HWND hwnd) {
    if (!Active()) return originalSetActiveWindow(hwnd);
    if (!IsTargetTreeWindow(hwnd)) { SetLastError(ERROR_ACCESS_DENIED); return nullptr; }
    return hwnd ? GetAncestor(hwnd, GA_ROOT) : Root();
}
BOOL WINAPI HookSetForegroundWindow(HWND hwnd) {
    if (!Active()) return originalSetForegroundWindow(hwnd);
    if (!IsTargetTreeWindow(hwnd)) { SetLastError(ERROR_ACCESS_DENIED); return FALSE; } return TRUE;
}
BOOL WINAPI HookBringWindowToTop(HWND hwnd) {
    if (Active() && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) return TRUE;
    return originalBringWindowToTop(hwnd);
}
VOID WINAPI HookSwitchToThisWindow(HWND hwnd, BOOL fUnknown) {
    if (Active() && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) return;
    originalSwitchToThisWindow(hwnd, fUnknown);
}
BOOL WINAPI HookSetWindowPos(HWND hwnd, HWND after, int x, int y, int cx, int cy, UINT flags) {
    if (Active() && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && CurrentThreadOwns(hwnd)) {
            InstallWindowSubclassForFilter(filter, hwnd);
        }
        bool rootTopmost = Root() && (GetWindowLongPtrW(Root(), GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;
        if (!rootTopmost && (GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0 && !IsWindowVisible(hwnd)) {
            RealSetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
        }
        SanitizeBackgroundWindowPos(hwnd, after, flags);
    }
    return originalSetWindowPos(hwnd, after, x, y, cx, cy, flags);
}
HDWP WINAPI HookDeferWindowPos(HDWP hdwp, HWND hwnd, HWND after, int x, int y, int cx, int cy, UINT flags) {
    if (Active() && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && CurrentThreadOwns(hwnd)) {
            InstallWindowSubclassForFilter(filter, hwnd);
        }
        SanitizeBackgroundWindowPos(hwnd, after, flags);
    }
    return originalDeferWindowPos(hdwp, hwnd, after, x, y, cx, cy, flags);
}
BOOL WINAPI HookShowWindow(HWND hwnd, int nCmdShow) {
    if (Active() && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && CurrentThreadOwns(hwnd)) {
            InstallWindowSubclassForFilter(filter, hwnd);
        }
        bool activating = (nCmdShow == SW_SHOWNORMAL || nCmdShow == SW_SHOWMAXIMIZED
            || nCmdShow == SW_SHOW || nCmdShow == SW_RESTORE || nCmdShow == SW_SHOWDEFAULT);
        bool nonActivatingShow = (nCmdShow == SW_SHOWNOACTIVATE || nCmdShow == SW_SHOWNA);
        if (activating || nonActivatingShow) {
            bool wasVisible = IsWindowVisible(hwnd) != FALSE;
            bool iconic = IsIconic(hwnd) != FALSE;
            if (wasVisible && !iconic && (nCmdShow == SW_SHOW || nCmdShow == SW_SHOWNORMAL
                || nCmdShow == SW_RESTORE || nCmdShow == SW_SHOWDEFAULT
                || nCmdShow == SW_SHOWNA || nCmdShow == SW_SHOWNOACTIVATE)) {
                return TRUE;
            }
            if (!wasVisible && !iconic && nCmdShow != SW_SHOWMAXIMIZED) {
                bool rootTopmost = Root() && (GetWindowLongPtrW(Root(), GWL_EXSTYLE) & WS_EX_TOPMOST) != 0;
                if (!rootTopmost && (GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST) != 0) {
                    RealSetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
                }
                HWND after = ComputeBackgroundInsertAfter(hwnd);
                RealSetWindowPos(hwnd, after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW);
                return FALSE;
            }
            if (iconic || nCmdShow == SW_SHOWMAXIMIZED) {
                if (nCmdShow == SW_SHOWMAXIMIZED && wasVisible && !iconic && IsZoomed(hwnd)) return TRUE;
                BOOL prev = originalShowWindow(hwnd, SW_SHOWNOACTIVATE);
                RealSetWindowPos(hwnd, ComputeBackgroundInsertAfter(hwnd), 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
                return prev;
            }
        }
    }
    return originalShowWindow(hwnd, nCmdShow);
}
BOOL WINAPI HookShowWindowAsync(HWND hwnd, int nCmdShow) {
    if (Active() && IsTopLevelTargetWindow(hwnd) && !IsUserInspectingTarget(hwnd)) {
        bool activating = (nCmdShow == SW_SHOWNORMAL || nCmdShow == SW_SHOWMAXIMIZED
            || nCmdShow == SW_SHOW || nCmdShow == SW_RESTORE || nCmdShow == SW_SHOWDEFAULT);
        if (activating) {
            if (IsWindowVisible(hwnd) && !IsIconic(hwnd)) return TRUE;
            return originalShowWindowAsync(hwnd, IsIconic(hwnd) ? SW_SHOWNOACTIVATE : SW_SHOWNA);
        }
    }
    return originalShowWindowAsync(hwnd, nCmdShow);
}
HWND WINAPI HookGetCapture() {
    if (!Active()) return originalGetCapture();
    std::lock_guard<std::mutex> lock(stateMutex); return CurrentThreadOwns(captureWindow) ? captureWindow : nullptr;
}
HWND WINAPI HookSetCapture(HWND hwnd) {
    if (!Active()) return originalSetCapture(hwnd);
    if (!IsTargetTreeWindow(hwnd)) { SetLastError(ERROR_ACCESS_DENIED); return nullptr; }
    std::lock_guard<std::mutex> lock(stateMutex); HWND previous = captureWindow; captureWindow = hwnd; return previous;
}
BOOL WINAPI HookReleaseCapture() {
    if (!Active()) return originalReleaseCapture();
    std::lock_guard<std::mutex> lock(stateMutex); captureWindow = nullptr; return TRUE;
}

void RecordRegistrations(const RAWINPUTDEVICE* devices, UINT count) {
    for (UINT i = 0; i < count; ++i) {
        const auto& device = devices[i];
        if (device.usUsagePage != 1 || (device.usUsage != 2 && device.usUsage != 6)) continue;
        registrations.erase(std::remove_if(registrations.begin(), registrations.end(), [&](const Registration& r) { return r.usage == device.usUsage; }), registrations.end());
        if (!(device.dwFlags & RIDEV_REMOVE)) registrations.push_back({device.usUsage, device.dwFlags, device.hwndTarget});
    }
}
BOOL WINAPI HookRegisterRawInputDevices(PCRAWINPUTDEVICE devices, UINT count, UINT size) {
    BOOL result = originalRegisterRawInputDevices(devices, count, size);
    if (result && Active() && size == sizeof(RAWINPUTDEVICE) && devices) {
        std::lock_guard<std::mutex> lock(stateMutex); RecordRegistrations(devices, count);
    }
    return result;
}
UINT WINAPI HookGetRawInputData(HRAWINPUT handle, UINT command, LPVOID out, PUINT size, UINT headerSize) {
    std::unique_lock<std::mutex> lock(stateMutex);
    auto found = packets.find(reinterpret_cast<ULONG_PTR>(handle));
    if (found == packets.end()) {
        lock.unlock();
        if (OwnToken(reinterpret_cast<ULONG_PTR>(handle))) { SetLastError(ERROR_INVALID_HANDLE); return UINT(-1); }
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && InTargetRawContext(filter)) {
            RAWINPUTHEADER header{}; UINT hdrSize = sizeof(header);
            if (originalGetRawInputData(handle, RID_HEADER, &header, &hdrSize, sizeof(RAWINPUTHEADER)) == sizeof(header)
                && (header.dwType == RIM_TYPEMOUSE || header.dwType == RIM_TYPEKEYBOARD)) {
                if (header.dwType == RIM_TYPEMOUSE) ++filter->mouseDrops; else ++filter->keyboardDrops;
                SetLastError(ERROR_INVALID_HANDLE);
                return UINT(-1);
            }
        }
        return originalGetRawInputData(handle, command, out, size, headerSize);
    }
    if (!size || headerSize != sizeof(RAWINPUTHEADER) || (command != RID_INPUT && command != RID_HEADER)) { SetLastError(ERROR_INVALID_PARAMETER); return static_cast<UINT>(-1); }
    const auto packet = found->second;
    UINT required = command == RID_HEADER ? sizeof(RAWINPUTHEADER) : packet->bytes;
    if (!out) { *size = required; return 0; }
    if (*size < required) { *size = required; SetLastError(ERROR_INSUFFICIENT_BUFFER); return static_cast<UINT>(-1); }
    std::memcpy(out, &packet->input, required); *size = required;
    if (command == RID_INPUT) { packet->read = true; ++rawReads; }
    return required;
}
UINT DrainKeptHidBufferPackets(PRAWINPUT out, PUINT size) {
    if (keptHidBufferPackets.empty()) return 0;
    UINT first = static_cast<UINT>(keptHidBufferPackets.front().size());
    if (!out) { *size = first; return 0; }
    if (*size < first) { *size = first; SetLastError(ERROR_INSUFFICIENT_BUFFER); return UINT(-1); }
    UINT offset = 0, count = 0;
    while (!keptHidBufferPackets.empty()) {
        const auto& bytes = keptHidBufferPackets.front();
        UINT pktBytes = static_cast<UINT>(bytes.size());
        UINT aligned = (pktBytes + 7u) & ~7u;
        if (offset + aligned > *size) break;
        std::memcpy(reinterpret_cast<BYTE*>(out) + offset, bytes.data(), pktBytes);
        if (aligned > pktBytes) std::memset(reinterpret_cast<BYTE*>(out) + offset + pktBytes, 0, aligned - pktBytes);
        offset += aligned; ++count;
        keptHidBufferPackets.pop_front();
    }
    return count;
}
UINT WINAPI HookGetRawInputBuffer(PRAWINPUT out, PUINT size, UINT headerSize) {
    if (!Active()) return originalGetRawInputBuffer(out, size, headerSize);
    if (!size || headerSize != sizeof(RAWINPUTHEADER)) { SetLastError(ERROR_INVALID_PARAMETER); return UINT(-1); }
    std::unique_lock<std::mutex> lock(stateMutex);
    const DWORD thread = GetCurrentThreadId();
    std::vector<ULONG_PTR> selected;
    for (auto token : pendingPackets) {
        auto found = packets.find(token);
        if (found != packets.end() && found->second->thread == thread && !found->second->read && !found->second->delivered) selected.push_back(token);
    }
    if (!selected.empty()) {
        UINT first = packets.at(selected.front())->bytes;
        if (!out) { *size = first; return 0; }
        if (*size < first) { *size = first; SetLastError(ERROR_INSUFFICIENT_BUFFER); return UINT(-1); }
        UINT offset = 0, count = 0;
        for (auto token : selected) {
            auto packet = packets.at(token);
            UINT aligned = (packet->bytes + 7u) & ~7u;
            if (offset + aligned > *size) break;
            std::memcpy(reinterpret_cast<BYTE*>(out) + offset, &packet->input, packet->bytes);
            if (aligned > packet->bytes) std::memset(reinterpret_cast<BYTE*>(out) + offset + packet->bytes, 0, aligned - packet->bytes);
            offset += aligned; ++count; ++rawReads; packets.erase(token);
        }
        pendingPackets.erase(std::remove_if(pendingPackets.begin(), pendingPackets.end(), [](ULONG_PTR token) { return packets.count(token) == 0; }), pendingPackets.end());
        lock.unlock();
        auto filter = RawFilterSnapshot();
        if (count > 0 && RawFilterEffective(filter)) filter->syntheticDeliveries += count;
        return count;
    }
    lock.unlock();
    auto filter = RawFilterSnapshot();
    if (!RawFilterEffective(filter) || !InTargetRawContext(filter)) return originalGetRawInputBuffer(out, size, headerSize);
    if (!keptHidBufferPackets.empty()) return DrainKeptHidBufferPackets(out, size);
    UINT probeSize = 0;
    if (!out) {
        UINT probeRet = originalGetRawInputBuffer(nullptr, &probeSize, headerSize);
        if (probeRet == UINT(-1)) return UINT(-1);
        if (probeSize == 0) { *size = 0; return 0; }
    }
    UINT scratchCapacity = std::max<UINT>(out && *size > 0 ? *size : 0u, std::max<UINT>(probeSize, 4096u));
    std::vector<BYTE> scratch(scratchCapacity);
    UINT ioSize = scratchCapacity;
    UINT rawCount = originalGetRawInputBuffer(reinterpret_cast<PRAWINPUT>(scratch.data()), &ioSize, headerSize);
    if (rawCount == UINT(-1)) return UINT(-1);
    if (rawCount == 0) { if (!out) *size = 0; return 0; }
    UINT offset = 0;
    for (UINT i = 0; i < rawCount; ++i) {
        if (offset + sizeof(RAWINPUTHEADER) > scratchCapacity) {
            FaultRawFilterHeader(filter); SetLastError(ERROR_INVALID_DATA); return UINT(-1);
        }
        const auto* packet = reinterpret_cast<const RAWINPUT*>(scratch.data() + offset);
        UINT dwSize = packet->header.dwSize;
        DWORD dwType = packet->header.dwType;
        UINT minimum = sizeof(RAWINPUTHEADER) + (dwType == RIM_TYPEMOUSE ? sizeof(RAWMOUSE) : sizeof(RAWKEYBOARD));
        if (dwSize < sizeof(RAWINPUTHEADER) || offset + dwSize > scratchCapacity || dwType > RIM_TYPEHID
            || ((dwType == RIM_TYPEMOUSE || dwType == RIM_TYPEKEYBOARD) && (dwSize < minimum || dwSize > sizeof(RAWINPUT)))) {
            FaultRawFilterHeader(filter); SetLastError(ERROR_INVALID_DATA); return UINT(-1);
        }
        if (dwType == RIM_TYPEMOUSE) ++filter->mouseDrops;
        else if (dwType == RIM_TYPEKEYBOARD) ++filter->keyboardDrops;
        else {
            keptHidBufferPackets.emplace_back(scratch.data() + offset, scratch.data() + offset + dwSize);
        }
        offset += (dwSize + 7u) & ~7u;
    }
    if (keptHidBufferPackets.empty()) {
        if (!out) *size = 0;
        return 0;
    }
    return DrainKeptHidBufferPackets(out, size);
}
bool OwnPacket(LPARAM token) { return OwnToken(static_cast<ULONG_PTR>(token)); }

bool IsolatedKeyboardThread() {
    GUITHREADINFO info{}; info.cbSize = sizeof(info);
    if (!GetGUIThreadInfo(GetCurrentThreadId(), &info)) return false;
    for (HWND hwnd : {info.hwndActive, info.hwndFocus, info.hwndCapture}) {
        DWORD pid = 0;
        if (hwnd && (!GetWindowThreadProcessId(hwnd, &pid) || pid != GetCurrentProcessId())) return false;
    }
    // Pre-existing attachment with no visible foreign GUI state is not detectable here.
    return true;
}
struct ThreadKeyboardScope;
thread_local ThreadKeyboardScope* keyboardScopeHead = nullptr;
struct ThreadKeyboardScope {
    ThreadKeyboardScope* previous = nullptr;
    BYTE saved[256]{};
    bool required = false, applied = false, linked = false;
    explicit ThreadKeyboardScope(const MSG* message) {
        BYTE snapshot[256]{};
        {
            std::lock_guard<std::mutex> lock(stateMutex);
            auto job = currentInput;
            if (!job || !job->keyMessage || !message || !job->delivered || job->thread != GetCurrentThreadId() || message->hwnd != job->message.hwnd || message->message != job->message.message || message->wParam != job->message.wParam || message->lParam != job->message.lParam || message->time != job->message.time) return;
            required = true;
            if (!Active() || job->cancelled) { inputQueueFailed.store(true); return; }
            std::memcpy(snapshot, job->keyboard, 256);
        }
        if (!IsolatedKeyboardThread() || !originalGetKeyboardState(saved) || !originalSetKeyboardState(snapshot)) { inputQueueFailed.store(true); return; }
        previous = keyboardScopeHead; keyboardScopeHead = this; linked = applied = true; ++keyboardScopes;
    }
    void Restore() {
        if (!applied) return;
        applied = false;
        if (originalSetKeyboardState(saved)) --keyboardScopes;
        else { keyboardRestoreFailed.store(true); inputQueueFailed.store(true); }
    }
    ~ThreadKeyboardScope() { Restore(); if (linked) keyboardScopeHead = previous; }
};
void RestoreThreadKeyboardScopes() {
    for (auto scope = keyboardScopeHead; scope; scope = scope->previous) scope->Restore();
}
BOOL WINAPI HookTranslateMessage(const MSG* message) {
    ThreadKeyboardScope scope(message);
    if (!scope.required && !HasRemovedOwnChar(message) && message && IsLegacyKeyMessage(message->message)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && IsTargetTreeWindow(message->hwnd)) return FALSE;
    }
    RecordPairTrace(currentInput, message, 3);
    BOOL result = scope.required && !scope.applied ? FALSE : originalTranslateMessage(message);
    if (result && scope.required && scope.applied && message) RecordTranslatedOwnChar(message->hwnd, message->lParam);
    RecordPairTrace(currentInput, message, 4); return result;
}
int WINAPI HookTranslateAcceleratorW(HWND hwnd, HACCEL table, LPMSG message) {
    ThreadKeyboardScope scope(message);
    if (!scope.required && !HasRemovedOwnChar(message) && message && IsLegacyKeyMessage(message->message)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && (IsTargetTreeWindow(hwnd) || IsTargetTreeWindow(message->hwnd))) return 0;
    }
    RecordPairTrace(currentInput, message, 9, 2);
    int result = scope.required && !scope.applied ? 0 : originalTranslateAcceleratorW(hwnd, table, message);
    RecordPairTrace(currentInput, message, 10, 2, static_cast<UINT>(result)); return result;
}
int WINAPI HookTranslateAcceleratorA(HWND hwnd, HACCEL table, LPMSG message) {
    ThreadKeyboardScope scope(message);
    if (!scope.required && !HasRemovedOwnChar(message) && message && IsLegacyKeyMessage(message->message)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && (IsTargetTreeWindow(hwnd) || IsTargetTreeWindow(message->hwnd))) return 0;
    }
    RecordPairTrace(currentInput, message, 9, 1);
    int result = scope.required && !scope.applied ? 0 : originalTranslateAcceleratorA(hwnd, table, message);
    RecordPairTrace(currentInput, message, 10, 1, static_cast<UINT>(result)); return result;
}
DWORD ThreadProcess(DWORD threadId) {
    HANDLE thread = OpenThread(THREAD_QUERY_LIMITED_INFORMATION, FALSE, threadId);
    if (!thread) return 0;
    DWORD pid = GetProcessIdOfThread(thread); CloseHandle(thread); return pid;
}
BOOL WINAPI HookAttachThreadInput(DWORD from, DWORD to, BOOL attach) {
    if (Active() && attach && (ThreadProcess(from) != GetCurrentProcessId() || ThreadProcess(to) != GetCurrentProcessId())) { SetLastError(ERROR_ACCESS_DENIED); return FALSE; }
    return originalAttachThreadInput(from, to, attach);
}

void AcknowledgeInput() {
    if (!currentInput || characterDispatchDepth) return;
    std::lock_guard<std::mutex> lock(stateMutex);
    auto job = currentInput;
    if (job->hasTrailingMessage && !job->trailingDelivered && !job->cancelled && Active()) return;
    if (!job->cancelled && Active()) { RecordPairTrace(job, job->hasTrailingMessage ? &job->trailingMessage : &job->message, 7); job->acknowledged = true; SetEvent(job->done); }
    currentInput.reset();
}
bool PostedInputAllowed(UINT flags) {
    // These are posted legacy messages; numeric keyboard/mouse IDs do not make them hardware input.
    return HIWORD(flags) == 0 || (HIWORD(flags) & QS_POSTMESSAGE) != 0;
}
bool TakeQueuedInput(LPMSG message, HWND window, UINT low, UINT high, UINT flags, UINT api = 0) {
    if (!Active() || inputQueueFailed.load() || !PostedInputAllowed(flags) || window == reinterpret_cast<HWND>(-1)) return false;
    bool found = false;
    HWND targetHwnd = nullptr;
    {
        std::lock_guard<std::mutex> lock(stateMutex);
        for (const auto& entry : queuedInputs) {
            auto job = entry.second;
            if (!(low == 0 && high == 0 || low <= job->message.message && high >= job->message.message) || job->thread != GetCurrentThreadId() || job->cancelled || (job->delivered && (!job->hasTrailingMessage || job->trailingDelivered)) || !IsTargetTreeWindow(job->message.hwnd) || (window && job->message.hwnd != window && !IsChild(window, job->message.hwnd))) continue;
            *message = job->delivered ? job->trailingMessage : job->message;
            targetHwnd = message->hwnd;
            RecordPairTrace(job, message, 2, api, flags, low, high);
            if (flags & PM_REMOVE) { if (job->delivered) job->trailingDelivered = true; else job->delivered = true; currentInput = job; }
            found = true;
            break;
        }
    }
    if (!found) return false;
    if (targetHwnd && IsWindow(targetHwnd)) {
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && targetHwnd != filter->root && GetPropW(targetHwnd, REA_RAW_FILTER_GENERATION) != reinterpret_cast<HANDLE>(filter->generation)) {
            InstallWindowSubclassForFilter(filter, targetHwnd);
        }
    }
    return true;
}
bool QueueInput(const ReaCommand& command) {
    HWND child = reinterpret_cast<HWND>(command.child);
    bool pair = command.vkey >= 0xd800 && command.vkey <= 0xdbff && command.scan >= 0xdc00 && command.scan <= 0xdfff;
    bool bmp = command.vkey > 0 && command.vkey <= 0xffff && !(command.vkey >= 0xd800 && command.vkey <= 0xdfff) && command.scan == 0;
    bool character = command.operation == REA_CHARACTER && command.message == WM_CHAR && (bmp || pair);
    bool mouse = command.operation == REA_MOUSE_MESSAGE && (command.message == WM_MOUSEMOVE || command.message >= WM_LBUTTONDOWN && command.message <= WM_MBUTTONUP && command.message != WM_LBUTTONDBLCLK && command.message != WM_RBUTTONDBLCLK || command.message == WM_MOUSEWHEEL || command.message == WM_MOUSEHWHEEL);
    bool key = command.operation == REA_KEY_MESSAGE && command.vkey > 0 && command.vkey < 255 && (command.message == WM_KEYDOWN || command.message == WM_KEYUP || command.message == WM_SYSKEYDOWN || command.message == WM_SYSKEYUP);
    if (inputQueueFailed.load() || (!character && !mouse && !key) || !IsTargetTreeWindow(child)) return false;
    POINT local{command.x, command.y};
    if (mouse) {
        HWND boundsTop = GetAncestor(child, GA_ROOT);
        if (!boundsTop || !IsTargetTreeWindow(boundsTop)) boundsTop = Root();
        RECT client{}; POINT topPoint = local;
        if (!GetClientRect(boundsTop, &client) || !ScreenToClient(boundsTop, &topPoint) || !PtInRect(&client, topPoint)) return false;
        if (command.message != WM_MOUSEWHEEL && command.message != WM_MOUSEHWHEEL && !ScreenToClient(child, &local)) return false;
        if (local.x < -32767 || local.x > 32767 || local.y < -32767 || local.y > 32767) return false;
    }
    auto job = std::make_shared<InputJob>();
    if (!job->done) return false;
    job->thread = GetWindowThreadProcessId(child, nullptr);
    ULONG_PTR token;
    {
        std::lock_guard<std::mutex> lock(stateMutex);
        token = 0x5245410000000000ULL | nextToken++;
        job->traceId = static_cast<UINT>(token);
        job->keyMessage = key; std::memcpy(job->keyboard, keys, 256);
        job->message.hwnd = child; job->message.message = command.message; job->message.wParam = character || key ? command.vkey : command.flags;
        job->message.lParam = character ? 1 : key ? static_cast<LPARAM>(static_cast<LONG>(command.flags)) : MAKELPARAM(static_cast<SHORT>(local.x), static_cast<SHORT>(local.y)); job->message.time = GetTickCount(); job->message.pt = mouse ? POINT{command.x, command.y} : cursor;
        if (character && pair) { job->hasTrailingMessage = true; job->trailingMessage = job->message; job->trailingMessage.wParam = command.scan; }
        RecordPairTrace(job, &job->message, 1); RecordPairTrace(job, &job->trailingMessage, 1);
        queuedInputs.emplace(token, job);
    }
    bool posted = PostMessageW(child, inputNotice, 0, static_cast<LPARAM>(token)) != 0;
    auto filter = RawFilterSnapshot();
    HANDLE waits[3]{job->done, ownerHandle, nullptr};
    DWORD waitCount = 2;
    if (filter && filter->stop) waits[waitCount++] = filter->stop;
    DWORD waited = posted ? WaitForMultipleObjects(waitCount, waits, FALSE, 2500) : WAIT_FAILED;
    std::lock_guard<std::mutex> lock(stateMutex);
    bool acknowledged = waited == WAIT_OBJECT_0 && job->acknowledged && !job->cancelled && Active() && !inputQueueFailed.load();
    if (!acknowledged) { job->cancelled = true; inputQueueFailed.store(true); }
    queuedInputs.erase(token);
    return acknowledged;
}

// The OS queue contains only harmless private notices. Public message APIs expose
// WM_INPUT while a packet exists. Buffer drains suppress only those own notices;
// physical messages never get removed/reposted to implement the private queue.
bool RawAllowed(UINT low, UINT high) { return low == 0 && high == 0 || low <= WM_INPUT && high >= WM_INPUT; }
bool TakeOwnMessage(LPMSG message, HWND window, UINT low, UINT high, UINT flags) {
    if (!Active() || !RawAllowed(low, high) || window == reinterpret_cast<HWND>(-1)) return false;
    std::lock_guard<std::mutex> lock(stateMutex);
    for (auto token : pendingPackets) {
        auto found = packets.find(token);
        if (found == packets.end()) continue;
        auto packet = found->second;
        if (packet->thread != GetCurrentThreadId() || packet->read || packet->delivered || (window && packet->target != window && !IsChild(window, packet->target))) continue;
        *message = MSG{}; message->hwnd = packet->target; message->message = WM_INPUT;
        message->wParam = packet->input.header.wParam; message->lParam = static_cast<LPARAM>(token);
        message->time = GetTickCount(); message->pt = cursor;
        if (flags & PM_REMOVE) packet->delivered = true;
        return true;
    }
    return false;
}
template<typename Reader> void RemovePeekedMessageIfNeeded(Reader original, const MSG* message, UINT flags) {
    if (!(flags & PM_REMOVE)) {
        MSG removed{};
        original(&removed, message->hwnd, message->message, message->message, PM_REMOVE);
    }
}
template<typename Reader> BOOL Peek(Reader original, LPMSG message, HWND window, UINT low, UINT high, UINT flags, UINT api) {
    // A nested pump may read human/unowned input; restore before any such read.
    RestoreThreadKeyboardScopes();
    PumpRawFilterJob();
    // Returning to the pump acknowledges consumption, not document modification.
    if (PostedInputAllowed(flags)) AcknowledgeInput();
    for (;;) {
        if (TakeQueuedInput(message, window, low, high, flags, api)) return TRUE;
        if (TakeOwnMessage(message, window, low, high, flags)) return TRUE;
        BOOL result = FALSE;
        {
            OwnDispatchScope unownedPeek(false, nullptr);
            result = original(message, window, low, high, flags);
        }
        if (!result) return FALSE;
        if ((message->message == rawNotice || message->message == inputNotice) && OwnToken(static_cast<ULONG_PTR>(message->lParam))) {
            // Consume only the harmless private wake notice. A range excluding raw
            // input must leave the packet itself queued for a later buffer/raw read.
            if (!(flags & PM_REMOVE)) {
                MSG removed{};
                if (!original(&removed, message->hwnd, message->message, message->message, PM_REMOVE)) return FALSE;
            }
            continue;
        }
        auto filter = RawFilterSnapshot();
        if (RawFilterEffective(filter) && IsTargetTreeWindow(message->hwnd)) {
            if (IsTranslatedCharMessage(message->message)) {
                if (MatchOwnTranslatedChar(message, (flags & PM_REMOVE) != 0, filter->generation)) return TRUE;
                RemovePeekedMessageIfNeeded(original, message, flags);
                ++filter->clientKeyDrops;
                continue;
            }
            if (IsLegacyKeyMessage(message->message)) {
                RemovePeekedMessageIfNeeded(original, message, flags);
                ++filter->clientKeyDrops;
                continue;
            }
            if (IsLegacyMouseMessage(message->message)) {
                RemovePeekedMessageIfNeeded(original, message, flags);
                ++filter->clientMouseDrops;
                continue;
            }
            if (message->message == WM_INPUT && !OwnPacket(message->lParam)) {
                RAWINPUTHEADER header{}; UINT size = sizeof(header);
                UINT read = originalGetRawInputData(reinterpret_cast<HRAWINPUT>(message->lParam), RID_HEADER, &header, &size, sizeof(header));
                UINT minimum = sizeof(RAWINPUTHEADER) + (header.dwType == RIM_TYPEMOUSE ? sizeof(RAWMOUSE) : sizeof(RAWKEYBOARD));
                if (read != sizeof(header) || size != sizeof(header) || header.dwSize < sizeof(header) || header.dwType > RIM_TYPEHID
                    || ((header.dwType == RIM_TYPEMOUSE || header.dwType == RIM_TYPEKEYBOARD) && (header.dwSize < minimum || header.dwSize > sizeof(RAWINPUT)))) {
                    FaultRawFilterHeader(filter);
                    return result;
                }
                if (header.dwType == RIM_TYPEMOUSE || header.dwType == RIM_TYPEKEYBOARD) {
                    RemovePeekedMessageIfNeeded(original, message, flags);
                    if (header.dwType == RIM_TYPEMOUSE) ++filter->mouseDrops; else ++filter->keyboardDrops;
                    if (GET_RAWINPUT_CODE_WPARAM(message->wParam) == RIM_INPUT) originalDefWindowProcW(message->hwnd, WM_INPUT, message->wParam, message->lParam);
                    continue;
                }
            }
        }
        return result;
    }
}
BOOL WINAPI HookPeekMessageW(LPMSG message, HWND window, UINT low, UINT high, UINT flags) { return Peek(originalPeekMessageW, message, window, low, high, flags, 2); }
BOOL WINAPI HookPeekMessageA(LPMSG message, HWND window, UINT low, UINT high, UINT flags) { return Peek(originalPeekMessageA, message, window, low, high, flags, 1); }
template<typename Reader> BOOL ReadMessage(Reader peek, LPMSG message, HWND window, UINT low, UINT high, UINT api) {
    if (window && window != reinterpret_cast<HWND>(-1) && !IsWindow(window)) { SetLastError(ERROR_INVALID_WINDOW_HANDLE); return -1; }
    for (;;) {
        if (Peek(peek, message, window, low, high, PM_REMOVE, api)) return message->message == WM_QUIT ? 0 : 1;
        // Clear old queue-change bits, recheck to close the wake race, then block
        // on new input. This does not claim QS_RAWINPUT emulation or OS ordering.
        GetQueueStatus(QS_ALLINPUT);
        if (Peek(peek, message, window, low, high, PM_REMOVE, api)) return message->message == WM_QUIT ? 0 : 1;
        if (MsgWaitForMultipleObjectsEx(0, nullptr, INFINITE, QS_ALLINPUT, 0) == WAIT_FAILED) return -1;
    }
}
BOOL WINAPI HookGetMessageW(LPMSG message, HWND window, UINT low, UINT high) { RestoreThreadKeyboardScopes(); return Active() ? ReadMessage(originalPeekMessageW, message, window, low, high, 4) : originalGetMessageW(message, window, low, high); }
BOOL WINAPI HookGetMessageA(LPMSG message, HWND window, UINT low, UINT high) { RestoreThreadKeyboardScopes(); return Active() ? ReadMessage(originalPeekMessageA, message, window, low, high, 3) : originalGetMessageA(message, window, low, high); }
template<typename Dispatcher> LRESULT Dispatch(Dispatcher original, const MSG* message) {
    ThreadKeyboardScope keyboardScope(message);
    if (keyboardScope.required && !keyboardScope.applied) return 0;
    bool ownCharacter = currentInput && message && message->hwnd == currentInput->message.hwnd && message->message == WM_CHAR && (message->wParam == currentInput->message.wParam || currentInput->hasTrailingMessage && message->wParam == currentInput->trailingMessage.wParam) && message->time == currentInput->message.time;
    if (ownCharacter && (!Active() || currentInput->cancelled)) { inputQueueFailed.store(true); return 0; }
    bool ownQueued = IsOwnQueuedMessage(message);
    bool ownChar = ConsumeRemovedOwnChar(message);
    bool ownRaw = message && message->message == WM_INPUT && OwnPacket(message->lParam);
    bool dispatchIsOwn = ownQueued || ownChar || ownRaw;
    auto filter = RawFilterSnapshot();
    if (message && CurrentThreadOwns(message->hwnd) && RawFilterEffective(filter) && IsTargetTreeWindow(message->hwnd)) {
        InstallWindowSubclassForFilter(filter, message->hwnd);
        if (!dispatchIsOwn) {
            if (IsLegacyMouseMessage(message->message)) { ++filter->clientMouseDrops; return 0; }
            if (IsLegacyKeyMessage(message->message)) { ++filter->clientKeyDrops; return 0; }
            if (message->message == WM_INPUT && DropPhysicalRawMessage(filter, message->hwnd, message->wParam, message->lParam, true)) return 0;
        }
    }
    if (dispatchIsOwn && RawFilterEffective(filter)) ++filter->syntheticDeliveries;
    OwnDispatchScope dispatchScope(dispatchIsOwn, message ? message->hwnd : nullptr, message ? message->message : 0, message ? message->wParam : 0, message ? message->lParam : 0);
    RecordPairTrace(currentInput, message, 5, original == originalDispatchMessageW ? 2 : 1);
    if (ownCharacter) ++characterDispatchDepth;
    LRESULT result = original(message);
    RecordPairTrace(currentInput, message, 6, original == originalDispatchMessageW ? 2 : 1);
    if (ownCharacter) --characterDispatchDepth;
    if (message && message->message == WM_INPUT && OwnToken(static_cast<ULONG_PTR>(message->lParam))) {
        std::lock_guard<std::mutex> lock(stateMutex);
        packets.erase(static_cast<ULONG_PTR>(message->lParam));
        pendingPackets.erase(std::remove(pendingPackets.begin(), pendingPackets.end(), static_cast<ULONG_PTR>(message->lParam)), pendingPackets.end());
    }
    return result;
}
LRESULT WINAPI HookDispatchMessageW(const MSG* message) { return Dispatch(originalDispatchMessageW, message); }
LRESULT WINAPI HookDispatchMessageA(const MSG* message) { return Dispatch(originalDispatchMessageA, message); }
LRESULT WINAPI HookDefWindowProcW(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == WM_INPUT && OwnPacket(lp)) return 0; return originalDefWindowProcW(hwnd, msg, wp, lp);
}
LRESULT WINAPI HookDefWindowProcA(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == WM_INPUT && OwnPacket(lp)) return 0; return originalDefWindowProcA(hwnd, msg, wp, lp);
}
UINT WINAPI HookGetRawInputDeviceList(PRAWINPUTDEVICELIST out, PUINT size, UINT structSize) {
    if (!Active()) return originalGetRawInputDeviceList(out, size, structSize);
    if (!size || structSize != sizeof(RAWINPUTDEVICELIST)) { SetLastError(ERROR_INVALID_PARAMETER); return static_cast<UINT>(-1); }
    UINT count = 0;
    if (originalGetRawInputDeviceList(nullptr, &count, structSize) == static_cast<UINT>(-1)) return static_cast<UINT>(-1);
    std::vector<RAWINPUTDEVICELIST> all(count + 2);
    if (count && originalGetRawInputDeviceList(all.data(), &count, structSize) == static_cast<UINT>(-1)) return static_cast<UINT>(-1);
    all[count++] = {mouseDevice, RIM_TYPEMOUSE}; all[count++] = {keyboardDevice, RIM_TYPEKEYBOARD};
    if (!out) { *size = count; return 0; }
    if (*size < count) { *size = count; SetLastError(ERROR_INSUFFICIENT_BUFFER); return static_cast<UINT>(-1); }
    std::copy_n(all.data(), count, out); *size = count; return count;
}
template<typename Char> UINT DeviceInfo(HANDLE device, UINT command, LPVOID out, PUINT size) {
    if (!size) { SetLastError(ERROR_INVALID_PARAMETER); return static_cast<UINT>(-1); }
    bool mouse = device == mouseDevice;
    if (command == RIDI_DEVICENAME) {
        std::wstring wide = std::wstring(L"\\\\?\\REA#VIRTUAL_") + (mouse ? L"MOUSE#" : L"KEYBOARD#") + configuration.nonce;
        std::basic_string<Char> name(wide.begin(), wide.end()); UINT needed = static_cast<UINT>(name.size() + 1);
        if (!out) { *size = needed; return 0; }
        if (*size < needed) { *size = needed; SetLastError(ERROR_INSUFFICIENT_BUFFER); return static_cast<UINT>(-1); }
        std::copy(name.begin(), name.end(), static_cast<Char*>(out)); static_cast<Char*>(out)[name.size()] = 0; *size = needed; return static_cast<UINT>(name.size());
    }
    if (command == RIDI_DEVICEINFO) {
        UINT needed = sizeof(RID_DEVICE_INFO);
        if (!out) { *size = needed; return 0; }
        if (*size < needed) { *size = needed; SetLastError(ERROR_INSUFFICIENT_BUFFER); return static_cast<UINT>(-1); }
        auto* info = static_cast<RID_DEVICE_INFO*>(out);
        if (info->cbSize != needed) { SetLastError(ERROR_INVALID_PARAMETER); return static_cast<UINT>(-1); }
        RID_DEVICE_INFO value{}; value.cbSize = needed; value.dwType = mouse ? RIM_TYPEMOUSE : RIM_TYPEKEYBOARD;
        if (mouse) { value.mouse.dwId = 0x524541; value.mouse.dwNumberOfButtons = 3; value.mouse.dwSampleRate = 60; value.mouse.fHasHorizontalWheel = TRUE; }
        else { value.keyboard.dwType = 4; value.keyboard.dwNumberOfFunctionKeys = 12; value.keyboard.dwNumberOfIndicators = 3; value.keyboard.dwNumberOfKeysTotal = 101; }
        *info = value; *size = needed; return needed;
    }
    SetLastError(ERROR_NOT_SUPPORTED); return static_cast<UINT>(-1);
}
UINT WINAPI HookGetRawInputDeviceInfoW(HANDLE device, UINT command, LPVOID out, PUINT size) {
    if (Active() && (device == mouseDevice || device == keyboardDevice)) return DeviceInfo<wchar_t>(device, command, out, size);
    return originalGetRawInputDeviceInfoW(device, command, out, size);
}
UINT WINAPI HookGetRawInputDeviceInfoA(HANDLE device, UINT command, LPVOID out, PUINT size) {
    if (Active() && (device == mouseDevice || device == keyboardDevice)) return DeviceInfo<char>(device, command, out, size);
    return originalGetRawInputDeviceInfoA(device, command, out, size);
}

void SetKey(UINT key, bool down) {
    if (key >= 256) return;
    bool previous = (keys[key] & 0x80) != 0;
    if (down && !previous) { pressed[key] = 1; if (key == VK_CAPITAL || key == VK_NUMLOCK || key == VK_SCROLL) keys[key] ^= 1; }
    keys[key] = static_cast<BYTE>((keys[key] & 1) | (down ? 0x80 : 0));
}
void Modifiers(UINT key, UINT scan, UINT flags, bool down) {
    SetKey(key, down);
    if (key == VK_SHIFT) SetKey(scan == 0x36 ? VK_RSHIFT : VK_LSHIFT, down);
    if (key == VK_CONTROL) SetKey(flags & 2 ? VK_RCONTROL : VK_LCONTROL, down);
    if (key == VK_MENU) SetKey(flags & 2 ? VK_RMENU : VK_LMENU, down);
    if (key == VK_LSHIFT || key == VK_RSHIFT) keys[VK_SHIFT] = keys[VK_LSHIFT] | keys[VK_RSHIFT];
    if (key == VK_LCONTROL || key == VK_RCONTROL) keys[VK_CONTROL] = keys[VK_LCONTROL] | keys[VK_RCONTROL];
    if (key == VK_LMENU || key == VK_RMENU) keys[VK_MENU] = keys[VK_LMENU] | keys[VK_RMENU];
}

bool NotifyRaw(const ReaCommand& command, const std::vector<Registration>& targets) {
    const bool keyboard = command.operation == REA_KEY;
    for (const auto& registration : targets) {
        if (registration.usage != (keyboard ? 6 : 2)) continue;
        HWND target = registration.target ? registration.target : Root();
        if (!InProcess(target)) { ++rawFailures; return false; }
        auto packet = std::make_shared<Packet>();
        packet->thread = GetWindowThreadProcessId(target, nullptr);
        packet->target = target;
        packet->bytes = sizeof(RAWINPUTHEADER) + (keyboard ? sizeof(RAWKEYBOARD) : sizeof(RAWMOUSE));
        packet->input.header = {static_cast<DWORD>(keyboard ? RIM_TYPEKEYBOARD : RIM_TYPEMOUSE), packet->bytes, keyboard ? keyboardDevice : mouseDevice, static_cast<WPARAM>((registration.flags & (RIDEV_INPUTSINK | RIDEV_EXINPUTSINK)) ? RIM_INPUTSINK : RIM_INPUT)};
        if (keyboard) {
            auto& key = packet->input.data.keyboard; key.MakeCode = static_cast<USHORT>(command.scan & 0xff); key.Flags = static_cast<USHORT>(command.flags & 7); key.VKey = static_cast<USHORT>(command.vkey); key.Message = command.message;
        } else {
            auto& mouse = packet->input.data.mouse;
            if (command.operation == REA_MOVE) {
                mouse.usFlags = MOUSE_MOVE_ABSOLUTE | MOUSE_VIRTUAL_DESKTOP;
                int left = GetSystemMetrics(SM_XVIRTUALSCREEN), top = GetSystemMetrics(SM_YVIRTUALSCREEN);
                int width = std::max(2, GetSystemMetrics(SM_CXVIRTUALSCREEN)), height = std::max(2, GetSystemMetrics(SM_CYVIRTUALSCREEN));
                mouse.lLastX = std::clamp<LONG>(static_cast<LONG>((command.x - left) * 65535LL / (width - 1)), 0, 65535);
                mouse.lLastY = std::clamp<LONG>(static_cast<LONG>((command.y - top) * 65535LL / (height - 1)), 0, 65535);
            } else if (command.operation == REA_BUTTON) {
                USHORT down = command.button == 1 ? RI_MOUSE_LEFT_BUTTON_DOWN : command.button == 2 ? RI_MOUSE_RIGHT_BUTTON_DOWN : RI_MOUSE_MIDDLE_BUTTON_DOWN;
                mouse.usButtonFlags = command.flags & 1 ? static_cast<USHORT>(down << 1) : down;
            } else { mouse.usButtonFlags = command.flags & 1 ? RI_MOUSE_HWHEEL : RI_MOUSE_WHEEL; mouse.usButtonData = static_cast<USHORT>(command.delta); }
        }
        ULONG_PTR token;
        {
            std::lock_guard<std::mutex> lock(stateMutex);
            if (packets.size() >= 1024) { ++overflows; return false; }
            token = 0x5245410000000000ULL | nextToken++;
            packets[token] = packet; pendingPackets.push_back(token); ++rawPackets;
        }
        // The application re-enters GetRawInputData: never hold stateMutex across this call.
        SetLastError(0);
        bool delivered = PostMessageW(target, rawNotice, packet->input.header.wParam, static_cast<LPARAM>(token)) != 0;
        {
            std::lock_guard<std::mutex> lock(stateMutex);
            if (!delivered) ++rawFailures;
            if (!delivered) {
                packets.erase(token);
                pendingPackets.erase(std::remove(pendingPackets.begin(), pendingPackets.end(), token), pendingPackets.end());
            }
        }
        if (!delivered) return false;
    }
    return true;
}

bool CreateHooks() {
    if (hooksCreated) return true;
    if (MH_Initialize() != MH_OK) return false;
    bool ok = true; int index = 0;
    struct CreatedHook { LPVOID trampoline; std::string family; };
    std::unordered_map<LPVOID, CreatedHook> addresses;
    auto add = [&](const char* name, LPVOID hook, LPVOID* original, const char* family) {
        auto address = reinterpret_cast<LPVOID>(GetProcAddress(GetModuleHandleW(L"user32.dll"), name));
        auto found = addresses.find(address);
        if (found != addresses.end()) {
            // Windows can export physical/logical cursor aliases at one address.
            // These pairs intentionally have identical private-state semantics.
            if (!*family || found->second.family != family) return MH_ERROR_ALREADY_CREATED;
            *original = found->second.trampoline; return MH_OK;
        }
        auto status = MH_CreateHook(address, hook, original);
        if (status == MH_OK) addresses[address] = {*original, family};
        return status;
    };
#define ADD_FAMILY(name, family) { ++index; auto status = add(#name, reinterpret_cast<LPVOID>(Hook##name), reinterpret_cast<LPVOID*>(&original##name), family); if (status != MH_OK && ok) { configuration.reserved2 = index * 100 + static_cast<int>(status); ok = false; } }
#define ADD(name) ADD_FAMILY(name, "")
    ADD_FAMILY(GetCursorPos, "read-cursor"); ADD_FAMILY(GetPhysicalCursorPos, "read-cursor"); ADD_FAMILY(SetCursorPos, "write-cursor"); ADD_FAMILY(SetPhysicalCursorPos, "write-cursor"); ADD(GetMessagePos);
    ADD(GetKeyState); ADD(GetAsyncKeyState); ADD(GetKeyboardState); ADD(SetKeyboardState);
    ADD(GetFocus); ADD(SetFocus); ADD(GetActiveWindow); ADD(SetActiveWindow); ADD(GetForegroundWindow); ADD(SetForegroundWindow);
    ADD(GetCapture); ADD(SetCapture); ADD(ReleaseCapture); ADD(RegisterRawInputDevices); ADD(GetRawInputData);
    ADD(GetRawInputDeviceList); ADD(GetRawInputDeviceInfoW); ADD(GetRawInputDeviceInfoA); ADD(DefWindowProcW); ADD(DefWindowProcA);
    ADD(GetRawInputBuffer); ADD(GetMessageW); ADD(GetMessageA); ADD(PeekMessageW); ADD(PeekMessageA); ADD(DispatchMessageW); ADD(DispatchMessageA);
    ADD(TranslateMessage); ADD_FAMILY(TranslateAcceleratorW, "translate-accelerator"); ADD_FAMILY(TranslateAcceleratorA, "translate-accelerator"); ADD(AttachThreadInput);
    ADD(EnumWindows);
    ADD(SetWindowPos); ADD(DeferWindowPos); ADD(BringWindowToTop);
    ADD(ShowWindow); ADD(ShowWindowAsync); ADD(SwitchToThisWindow);
#undef ADD
#undef ADD_FAMILY
    if (!ok) { MH_DisableHook(MH_ALL_HOOKS); MH_RemoveHook(MH_ALL_HOOKS); MH_Uninitialize(); return false; }
    hooksCreated = true; return true;
}
void Disable() {
    ConfigureRawFilter(false);
    { std::lock_guard<std::mutex> lock(pairTraceMutex); pairTraceEnabled = false; pairTraceCount = 0; pairTraceOverflow = false; }
    HWND root = Root();
    HWND prevFocus = nullptr;
    { std::lock_guard<std::mutex> lock(stateMutex); prevFocus = focusWindow; }
    enabled.store(false, std::memory_order_release);
    MH_DisableHook(MH_ALL_HOOKS);
    {
        std::lock_guard<std::mutex> lock(stateMutex);
        for (auto& entry : queuedInputs) { entry.second->cancelled = true; SetEvent(entry.second->done); }
        queuedInputs.clear();
        std::memset(keys, 0, 256); std::memset(pressed, 0, 256); buttons = 0; focusWindow = captureWindow = nullptr; packets.clear(); pendingPackets.clear(); registrations.clear();
    }
    if (hooksCreated && root && IsWindow(root)) {
        SendVirtualActivation(false, root, prevFocus);
        NudgeOcclusionAndRepaint(root);
    }
}
LRESULT CALLBACK ControlProc(HWND hwnd, UINT message, WPARAM wp, LPARAM lp) {
    if (message == WM_TIMER && (!ownerHandle || WaitForSingleObject(ownerHandle, 0) != WAIT_TIMEOUT)) { Disable(); DestroyWindow(hwnd); PostQuitMessage(0); return 0; }
    if (message != WM_COPYDATA) return DefWindowProcW(hwnd, message, wp, lp);
    auto* data = reinterpret_cast<COPYDATASTRUCT*>(lp); DWORD sender = 0;
    GetWindowThreadProcessId(reinterpret_cast<HWND>(wp), &sender);
    if (!data || data->dwData != REA_COPYDATA || data->cbData != sizeof(ReaCommand) || !data->lpData || sender != configuration.ownerPid) return 0;
    const auto command = *static_cast<const ReaCommand*>(data->lpData);
    if (command.version != REA_VERSION || command.size != sizeof(command) || std::wcsncmp(command.nonce, configuration.nonce, 40) != 0) return 0;
    if (command.operation == REA_DETACH) { Disable(); DestroyWindow(hwnd); PostQuitMessage(0); return 1 | (keyboardScopes.load() ? 32 : 0) | (keyboardRestoreFailed.load() ? 64 : 0); }
    if (!Active()) return 0;
    if (command.operation == REA_RAW_FILTER_CONFIG) {
        if (command.flags > 1) return 0;
        return ConfigureRawFilter(command.flags == 1) ? RawFilterQuery(0) : 0;
    }
    if (command.operation == REA_RAW_FILTER_QUERY) return RawFilterQuery(command.flags);
    if (command.operation == REA_PAIR_TRACE_CONFIG || command.operation == REA_PAIR_TRACE_READ) return PairTraceControl(command);
    if (command.operation == REA_QUERY) {
        // Packed diagnostics: flags in low byte, successful data reads in high bits.
        std::lock_guard<std::mutex> lock(stateMutex);
        return static_cast<LRESULT>(1 | (rawFailures ? 4 : 0) | (overflows ? 8 : 0) | (inputQueueFailed.load() ? 16 : 0) | (keyboardScopes.load() ? 32 : 0) | (keyboardRestoreFailed.load() ? 64 : 0) | (rawReads << 16));
    }
    if (command.child && !IsTargetTreeWindow(reinterpret_cast<HWND>(command.child))) return 0;
    if (inputQueueFailed.load()) return 0;
    if (command.operation == REA_CHARACTER || command.operation == REA_MOUSE_MESSAGE || command.operation == REA_KEY_MESSAGE) return QueueInput(command) ? 1 : 0;
    std::vector<Registration> targets;
    bool suppressLegacy = false;
    {
        std::lock_guard<std::mutex> lock(stateMutex);
        cursor = POINT{command.x, command.y}; buttons = command.buttons;
        if (command.operation == REA_BUTTON) {
            SetKey(command.button == 1 ? VK_LBUTTON : command.button == 2 ? VK_RBUTTON : VK_MBUTTON, !(command.flags & 1));
            captureWindow = buttons ? reinterpret_cast<HWND>(command.child) : nullptr;
        }
        if (command.operation == REA_KEY) Modifiers(command.vkey, command.scan, command.flags, !(command.flags & 1));
        targets = registrations;
        for (const auto& target : targets) if (target.usage == (command.operation == REA_KEY ? 6 : 2) && (target.flags & RIDEV_NOLEGACY) == RIDEV_NOLEGACY) suppressLegacy = true;
    }
    if (command.operation == REA_FOCUS || command.operation == REA_BUTTON && !(command.flags & 1)) {
        HWND previous = nullptr;
        bool force = command.operation == REA_FOCUS && (command.flags & 1) != 0;
        if (!SetPrivateFocus(reinterpret_cast<HWND>(command.child), previous, force)) return 0;
        if (command.operation == REA_FOCUS && (command.flags & 2) != 0) {
            HWND target = reinterpret_cast<HWND>(command.child);
            SendVirtualActivation(true, Root(), (target && IsTargetTreeWindow(target)) ? target : focusWindow);
        }
    }
    if (command.operation != REA_FOCUS && !NotifyRaw(command, targets)) return 0;
    return 1 | (suppressLegacy ? 2 : 0);
}

DWORD WINAPI Worker(void* parameter) {
    auto ready = static_cast<HANDLE>(parameter);
    rawNotice = RegisterWindowMessageW(L"REA.OwnTargetInput.RawPacket.v1");
    inputNotice = RegisterWindowMessageW(L"REA.OwnTargetInput.Message.v1");
    WNDCLASSW wc{}; wc.lpfnWndProc = ControlProc; wc.hInstance = moduleHandle; wc.lpszClassName = L"REA.OwnTargetInput.Control";
    RegisterClassW(&wc);
    std::wstring title = L"REA.TargetInput.Control";
    controlWindow = CreateWindowExW(0, wc.lpszClassName, title.c_str(), 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr, moduleHandle, nullptr);
    if (!controlWindow || !CreateHooks()) {
        configuration.status = -1;
        if (controlWindow) DestroyWindow(controlWindow);
        controlWindow = nullptr;
        if (ownerHandle) { CloseHandle(ownerHandle); ownerHandle = nullptr; }
        SetEvent(ready); return 1;
    }
    UINT count = 0; GetRegisteredRawInputDevices(nullptr, &count, sizeof(RAWINPUTDEVICE));
    std::vector<RAWINPUTDEVICE> initial(count);
    if (count && GetRegisteredRawInputDevices(initial.data(), &count, sizeof(RAWINPUTDEVICE)) != static_cast<UINT>(-1)) {
        std::lock_guard<std::mutex> lock(stateMutex); RecordRegistrations(initial.data(), count);
    }
    originalGetCursorPos(&cursor); focusWindow = Root();
    if (MH_EnableHook(MH_ALL_HOOKS) != MH_OK) {
        Disable(); configuration.status = -2; DestroyWindow(controlWindow); controlWindow = nullptr;
        if (ownerHandle) { CloseHandle(ownerHandle); ownerHandle = nullptr; }
        SetEvent(ready); return 1;
    }
    inputQueueFailed.store(false);
    enabled.store(true, std::memory_order_release); configuration.control = reinterpret_cast<std::uint64_t>(controlWindow); configuration.status = 1;
    // Wake occluded Chromium/Electron targets and establish private active state without OS foreground steal.
    NudgeOcclusionAndRepaint(Root());
    SendVirtualActivation(true, Root(), focusWindow);
    SetTimer(controlWindow, 1, 100, nullptr); SetEvent(ready);
    MSG message;
    while (GetMessageW(&message, nullptr, 0, 0) > 0) { TranslateMessage(&message); DispatchMessageW(&message); }
    if (ownerHandle) { CloseHandle(ownerHandle); ownerHandle = nullptr; }
    controlWindow = nullptr; return 0;
}
}

extern "C" __declspec(dllexport) DWORD WINAPI REA_Initialize(void* parameter) {
    std::lock_guard<std::mutex> initialization(initializationMutex);
    auto* incoming = static_cast<ReaInit*>(parameter);
    if (!incoming || incoming->version != REA_VERSION || incoming->size != sizeof(ReaInit) || incoming->nonce[39] != 0 || enabled.load() || keyboardScopes.load() || keyboardRestoreFailed.load()) return 1;
    // An inactive worker can still be unwinding after DETACH. It must finish before
    // any global owner/configuration is replaced for the next lease.
    if (workerThread) {
        if (WaitForSingleObject(workerThread, 5000) != WAIT_OBJECT_0) return 7;
        CloseHandle(workerThread); workerThread = nullptr;
    }
    configuration = *incoming;
    rawFilterReason.store(RAW_REASON_NONE);
    { std::lock_guard<std::mutex> lock(stateMutex); rawFilter.reset(); }
    if (!InProcess(Root()) || GetAncestor(Root(), GA_ROOT) != Root()) return 2;
    ownerHandle = OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, FALSE, configuration.ownerPid);
    FILETIME created{}, exited{}, kernel{}, user{};
    if (!ownerHandle || !GetProcessTimes(ownerHandle, &created, &exited, &kernel, &user) || (static_cast<std::uint64_t>(created.dwHighDateTime) << 32 | created.dwLowDateTime) != configuration.ownerStart) return 3;
    mouseDevice = reinterpret_cast<HANDLE>(0x5245414D00000001ULL); keyboardDevice = reinterpret_cast<HANDLE>(0x5245414B00000001ULL);
    HANDLE ready = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    HANDLE thread = CreateThread(nullptr, 0, Worker, ready, 0, nullptr);
    if (!thread) { CloseHandle(ready); return 4; }
    workerThread = thread;
    DWORD waited = WaitForSingleObject(ready, 5000);
    if (waited != WAIT_OBJECT_0) return 5;
    *incoming = configuration;
    CloseHandle(ready); return configuration.status == 1 ? 0 : 6;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) moduleHandle = instance;
    return TRUE;
}

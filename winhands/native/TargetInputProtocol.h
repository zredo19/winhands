#pragma once
#include <windows.h>
#include <cstdint>

constexpr std::uint32_t REA_VERSION = 1;
constexpr ULONG_PTR REA_COPYDATA = 0x52454132;

struct ReaInit {
    std::uint32_t version, size, ownerPid, reserved;
    std::uint64_t ownerStart, root, control;
    wchar_t nonce[40];
    std::int32_t status, reserved2;
};

enum ReaOperation : std::uint32_t {
    REA_MOVE = 1, REA_BUTTON = 2, REA_WHEEL = 3, REA_KEY = 4,
    REA_FOCUS = 5, REA_QUERY = 6, REA_DETACH = 7, REA_CHARACTER = 8, REA_MOUSE_MESSAGE = 9, REA_KEY_MESSAGE = 10,
    REA_PAIR_TRACE_CONFIG = 11, REA_PAIR_TRACE_READ = 12,
    REA_RAW_FILTER_CONFIG = 13, REA_RAW_FILTER_QUERY = 14
};

constexpr wchar_t REA_RAW_PROBE_CLASS[] = L"REA.Independent.InputProbe";
constexpr wchar_t REA_RAW_PROBE_PROFILE[] = L"REA.InputProbe.RawIndividual.v1";
constexpr ULONG_PTR REA_RAW_PROBE_MARKER = 0x52415731;
constexpr wchar_t REA_RAW_FILTER_GENERATION[] = L"REA.OwnTargetInput.RawFilter.Generation";
constexpr wchar_t REA_PROBE_WINDOW_GENERATION[] = L"REA.InputProbe.WindowGeneration.v1";

struct ReaCommand {
    std::uint32_t version, size, operation, flags;
    std::int32_t x, y, delta;
    // REA_CHARACTER uses vkey for BMP/high surrogate and scan for its adjacent low surrogate (otherwise zero).
    std::uint32_t buttons, button, vkey, scan, message;
    std::uint64_t child;
    wchar_t nonce[40];
};

static_assert(sizeof(ReaInit) == 128, "x64 initialization ABI");
static_assert(sizeof(ReaCommand) == 136, "x64 command ABI");
static_assert(sizeof(RAWINPUTHEADER) == 24 && sizeof(RAWMOUSE) == 24, "x64 raw mouse ABI");
static_assert(sizeof(RAWKEYBOARD) == 16 && offsetof(RAWINPUT, data) == 24, "x64 raw keyboard ABI");

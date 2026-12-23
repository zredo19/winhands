"""Started detached by the server (outside its job): waits for that server to exit, then puts back the windows it
left parked off-screen. Parked windows wait off-screen between the steps of a task; a killed server (MCP
reconnect, closed session) runs no atexit, and they would stay off-screen until winhands started again.
Usage: pythonw -m winhands.watchdog <server pid>"""
import ctypes
import ctypes.wintypes as _W
import sys


def main(pid):
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes, k.OpenProcess.restype = (_W.DWORD, _W.BOOL, _W.DWORD), ctypes.c_void_p
    k.WaitForSingleObject.argtypes, k.WaitForSingleObject.restype = (ctypes.c_void_p, ctypes.c_uint32), ctypes.c_uint32
    k.CloseHandle.argtypes, k.CloseHandle.restype = (ctypes.c_void_p,), _W.BOOL
    h = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return  # already gone: the next winhands start recovers its windows
    k.WaitForSingleObject(h, 0xFFFFFFFF)  # INFINITE
    k.CloseHandle(h)
    from winhands.uia import recover_ghosts  # heavy import only once there is work
    recover_ghosts()


if __name__ == "__main__":
    main(int(sys.argv[1]))

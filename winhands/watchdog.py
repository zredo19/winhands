"""Started detached by the server (outside its job): waits for that server to exit, then puts back the windows it
left parked off-screen. Parked windows wait off-screen between the steps of a task; a killed server (MCP
reconnect, closed session) runs no atexit, and they would stay off-screen until winhands started again.
Usage: pythonw -m winhands.watchdog <server pid>"""
import ctypes
import sys


def main(pid):
    k = ctypes.windll.kernel32
    k.OpenProcess.restype = ctypes.c_void_p
    k.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    k.CloseHandle.argtypes = (ctypes.c_void_p,)
    h = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return  # already gone: the next winhands start recovers its windows
    k.WaitForSingleObject(h, 0xFFFFFFFF)  # INFINITE
    k.CloseHandle(h)
    from winhands.uia import recover_ghosts  # heavy import only once there is work
    recover_ghosts()


if __name__ == "__main__":
    main(int(sys.argv[1]))

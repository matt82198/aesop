"""Share-mode lock holder for test_event_store_append_lock.py (Windows only).

Usage: python event_store_share_holder.py <lock_path> <seconds>

Opens the append-lock sidecar with CreateFileW and share mode 0, so no other process can open
it while this one holds the handle. Prints READY once held, keeps the handle for <seconds>,
closes it and exits 0. An open failure prints "ERR <winerror>" and exits 1.
"""
import ctypes
import sys
import time
from ctypes import wintypes

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_ALWAYS = 4
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def main(argv):
    lock_path, seconds = argv[1], float(argv[2])
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.c_void_p]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateFileW(lock_path, GENERIC_READ | GENERIC_WRITE, 0, None,
                                  OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, None)
    if handle in (None, INVALID_HANDLE_VALUE):
        sys.stdout.write("ERR %d\n" % ctypes.get_last_error())
        sys.stdout.flush()
        return 1
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    time.sleep(seconds)  # sleep-ok: holder keeps the exclusive share-mode handle open
    kernel32.CloseHandle(handle)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

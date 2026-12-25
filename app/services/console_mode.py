"""Console settings used only by the running tool on Windows."""

import ctypes
import sys
from ctypes import wintypes


def disable_quick_edit(kernel32=None):
    """Stop accidental text selection from blocking writes to this console."""
    if kernel32 is None:
        if sys.platform != "win32":
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL
        handle = kernel32.GetStdHandle(wintypes.DWORD(-10).value)
        mode = wintypes.DWORD()
        if not handle or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        new_mode = (mode.value | 0x0080) & ~0x0040  # EXTENDED_FLAGS, QUICK_EDIT
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except (AttributeError, OSError, TypeError, ValueError):
        return False

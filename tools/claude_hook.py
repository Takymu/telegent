"""Preserve hook stdio when the client runs through pythonw.exe on Windows."""
import os
from pathlib import Path
import runpy
import sys


def restore_standard_streams():
    if os.name != 'nt':
        return
    import ctypes
    import msvcrt

    get_handle = ctypes.WinDLL('kernel32', use_last_error=True).GetStdHandle
    get_handle.argtypes = [ctypes.c_ulong]
    get_handle.restype = ctypes.c_void_p
    invalid = ctypes.c_void_p(-1).value
    for name, number, mode in (('stdin', -10, 'r'), ('stdout', -11, 'w'), ('stderr', -12, 'w')):
        handle = get_handle(number)
        if not handle or handle == invalid:
            continue
        try:
            flags = os.O_RDONLY if mode == 'r' else os.O_WRONLY
            descriptor = msvcrt.open_osfhandle(handle, flags)
            setattr(sys, name, os.fdopen(descriptor, mode, encoding='utf-8', errors='replace', closefd=False))
        except OSError:
            continue


def main():
    restore_standard_streams()
    client = str(Path(__file__).resolve().parent.parent / 'tg.py')
    sys.argv = [client, *sys.argv[1:]]
    runpy.run_path(client, run_name='__main__')


if __name__ == '__main__':
    main()

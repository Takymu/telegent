"""Read the current document URL of a desktop app through Windows UI Automation.

No input synthesis, titles, browser debugging, or background command windows.
Keep COM objects confined to the calling thread.
"""
import ctypes as c
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import uuid


class Variant(c.Structure):
    _fields_ = [('vt', c.c_ushort), ('reserved', c.c_ushort * 3),
                ('value', c.c_void_p), ('padding', c.c_void_p)]


Ptr = c.c_void_p
Int = c.c_int32


def guid(value):
    return c.create_string_buffer(uuid.UUID(value).bytes_le)


def call(obj, slot, args, *values):
    # COM vtable slots from UIAutomationClient.h, HRESULT return type.
    method = c.WINFUNCTYPE(Int, Ptr, *args)(c.cast(obj, c.POINTER(c.POINTER(Ptr)))[0][slot])
    result = method(obj, *values)
    if result < 0:
        raise OSError('UI Automation call failed', result)


@contextmanager
def interface(fn, *args):
    ptr = Ptr()
    fn(*args, c.byref(ptr))
    if not ptr:
        raise OSError('UI Automation unavailable')
    try:
        yield ptr
    finally:
        call(ptr, 2, ())  # IUnknown::Release


def property_text(element, key):
    value = Variant()
    call(element, 10, (Int, Ptr), key, c.byref(value))
    try:
        if value.vt == 8 and value.value:  # VT_BSTR
            return c.wstring_at(value.value)
        return ''
    finally:
        c.windll.oleaut32.VariantClear(c.byref(value))


def documents(hwnd):
    """Top-level Electron web areas only. Don't traverse prompt or chat text."""
    ole = c.windll.ole32
    result = ole.CoInitializeEx(None, 0)
    if result < 0:
        raise OSError('COM unavailable')
    try:
        with interface(ole.CoCreateInstance, guid('ff48dba4-60ef-4201-aa87-54103eef594e'),
                       None, 1, guid('30cbe57d-d9d0-452a-ab13-7ac5ac4825ee')) as ui, \
                interface(call, ui, 6, (Ptr, Ptr), hwnd) as window, \
                interface(call, ui, 23, (Int, Variant, Ptr), 30003,
                          Variant(vt=3, value=50030)) as condition, \
                interface(call, window, 6, (Int, Ptr, Ptr), 4, condition) as elements:
            size = Int()
            call(elements, 3, (Ptr,), c.byref(size))
            views = []
            for index in range(size.value):
                with interface(call, elements, 4, (Int, Ptr), index) as element:
                    if property_text(element, 30011) == 'RootWebArea':
                        views.append((property_text(element, 30045), property_text(element, 30005)))
            return views
    finally:
        ole.CoUninitialize()


def process_path(pid):
    kernel = c.windll.kernel32
    kernel.OpenProcess.restype = Ptr
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise OSError('Desktop process unavailable')
    try:
        buf = c.create_unicode_buffer(32768)
        size = Int(len(buf))
        if not kernel.QueryFullProcessImageNameW(Ptr(handle), 0, buf, c.byref(size)):
            raise OSError('Cannot identify desktop process')
        return Path(buf.value)
    finally:
        kernel.CloseHandle(Ptr(handle))


def parent_apps():
    """Inspect ancestors of connect, not unrelated installations or running windows."""
    if os.name != 'nt':
        return
    class Process(c.Structure):
        _fields_ = [('size', Int), ('usage', Int), ('pid', Int), ('heap', Ptr),
                    ('module', Int), ('threads', Int), ('parent', Int), ('priority', Int),
                    ('flags', Int), ('name', c.c_wchar * 260)]
    kernel = c.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = Ptr
    handle = Ptr(kernel.CreateToolhelp32Snapshot(2, 0))
    if handle.value == Ptr(-1).value:
        return
    tree = {}
    try:
        item = Process(size=c.sizeof(Process))
        more = kernel.Process32FirstW(handle, c.byref(item))
        while more:
            tree[item.pid] = item.parent
            more = kernel.Process32NextW(handle, c.byref(item))
    finally:
        kernel.CloseHandle(handle)
    pid = os.getpid()
    while pid in tree:
        pid = tree.pop(pid)
        try:
            yield process_path(pid)
        except OSError:
            return


def windows(names):
    if os.name != 'nt':
        raise OSError('Desktop presence requires Windows')
    result = []
    user = c.windll.user32

    @c.WINFUNCTYPE(Int, Ptr, Ptr)
    def visit(hwnd, _):
        if user.IsWindowVisible(Ptr(hwnd)):
            pid = Int()
            user.GetWindowThreadProcessId(Ptr(hwnd), c.byref(pid))
            try:
                path = process_path(pid.value)
            except OSError:
                return 1
            if path.name.lower() in names:
                result.append((pid.value, path, hwnd))
        return 1

    user.EnumWindows(visit, None)
    return result


def verify_peer(sock, pid):
    """Check the connected IPv4 loopback server before sending KAP credentials."""
    host, port = sock.getpeername()
    local, client_port = sock.getsockname()
    if local != '127.0.0.1' or host != local:
        raise OSError('Expected a loopback socket')
    table = c.windll.iphlpapi.GetExtendedTcpTable
    size = Int()
    # TCP_TABLE_OWNER_PID_CONNECTIONS: count followed by MIB_TCPROW_OWNER_PID.
    for _ in range(3):
        buf = c.create_string_buffer(size.value) if size.value else None
        result = table(buf, c.byref(size), False, socket.AF_INET, 4, 0)
        if result == 122:  # ERROR_INSUFFICIENT_BUFFER
            continue
        if result or buf is None:
            break
        for i in range(Int.from_buffer(buf).value):
            state, src, sport, dst, dport, owner = (c.c_uint32 * 6).from_buffer(buf, 4 + 24*i)
            if (state == 5 and src == dst == 0x0100007f and owner == pid
                    and sport == socket.htons(port) and dport == socket.htons(client_port)):
                return
        break
    raise OSError('Kimi desktop does not own this connection')

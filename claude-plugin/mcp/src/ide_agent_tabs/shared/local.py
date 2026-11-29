from __future__ import annotations

import contextlib
import functools
import io
import os
import socket
import stat
import sys
import threading
from collections.abc import Iterator
from typing import Any, Callable, Protocol, cast

from ..files import ensure_private_dir
from .front import KEEPALIVE_TIMEOUT_S, Front, Handler
from .peer import Peer, endpoint_for, pipe_peer, still, unix_peer

_ACCEPT_JOIN_S = 2.0
_RETRY_S = 1.0
_PIPE_ACCESS_DUPLEX = 0x3
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_PIPE_TYPE_BYTE = 0x0
_PIPE_WAIT = 0x0
_PIPE_REJECT_REMOTE_CLIENTS = 0x8
_PIPE_UNLIMITED_INSTANCES = 255
_PIPE_BUFFER = 65536
_OPEN_EXISTING = 3
_SDDL_REVISION_1 = 1
_PIPE_CLIENT_ACCESS = 0x12019F
_ERROR_BROKEN_PIPE = 109
_ERROR_NO_DATA = 232
_ERROR_PIPE_NOT_CONNECTED = 233
_ERROR_PIPE_CONNECTED = 535
_ERROR_OPERATION_ABORTED = 995


class LocalHandler(Handler):
    def __init__(self, request: Any, client_address: Any, server: Front, peer: Peer | None) -> None:
        self.peer = peer
        super().__init__(request, client_address, server)

    def connection_pid(self, hint: int | None) -> int | None:
        return None if self.peer is None else still(self.peer)


class _Connection(Protocol):
    def serve(self, front: Front) -> None: ...

    def discard(self) -> None: ...


class _Transport(Protocol):
    def accept(self) -> _Connection | None: ...

    def wake(self) -> None: ...

    def close(self) -> None: ...


class _UnixConnection:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def serve(self, front: Front) -> None:
        try:
            peer = unix_peer(self.sock)
            if peer is not None:
                LocalHandler(self.sock, "local", front, peer)
        finally:
            self.discard()

    def discard(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_WR)
        self.sock.close()


def _unix_socket() -> socket.socket:
    if sys.platform == "win32":
        raise OSError("no Unix sockets here")
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


class _UnixTransport:
    def __init__(self, path: str) -> None:
        self.path = path
        ensure_private_dir(os.path.dirname(path))
        self._unlink_stale()
        self.sock = _unix_socket()
        # bind creates the file with the process umask, so the mask is set around it and the mode is set again after.
        old_mask = os.umask(0o177)
        try:
            self.sock.bind(path)
            os.chmod(path, 0o600)
            self.sock.listen(128)
        except BaseException:
            self.sock.close()
            raise
        finally:
            os.umask(old_mask)
        found = os.lstat(path)
        self._identity = (found.st_dev, found.st_ino)

    def _unlink_stale(self) -> None:
        try:
            found = os.lstat(self.path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(found.st_mode):
            raise OSError(f"{self.path} exists and is not a socket")
        os.unlink(self.path)

    def accept(self) -> _Connection | None:
        sock, _ = self.sock.accept()
        return _UnixConnection(sock)

    def wake(self) -> None:
        with contextlib.suppress(OSError), _unix_socket() as sock:
            sock.settimeout(1.0)
            sock.connect(self.path)

    def close(self) -> None:
        self.sock.close()
        with contextlib.suppress(OSError):
            found = os.lstat(self.path)
            if (found.st_dev, found.st_ino) == self._identity:
                os.unlink(self.path)


@functools.cache
def _kernel32() -> Any:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    pointer = ctypes.c_void_p
    k32.CreateNamedPipeW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        pointer,
    )
    k32.CreateNamedPipeW.restype = handle
    k32.ConnectNamedPipe.argtypes = (handle, pointer)
    k32.ConnectNamedPipe.restype = wintypes.BOOL
    k32.FlushFileBuffers.argtypes = (handle,)
    k32.FlushFileBuffers.restype = wintypes.BOOL
    k32.PeekNamedPipe.argtypes = (handle, pointer, wintypes.DWORD, pointer, pointer, pointer)
    k32.PeekNamedPipe.restype = wintypes.BOOL
    k32.CancelIoEx.argtypes = (handle, pointer)
    k32.CancelIoEx.restype = wintypes.BOOL
    k32.ReadFile.argtypes = (handle, pointer, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), pointer)
    k32.ReadFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = (handle, pointer, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), pointer)
    k32.WriteFile.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, pointer, wintypes.DWORD, wintypes.DWORD, handle)
    k32.CreateFileW.restype = handle
    k32.CloseHandle.argtypes = (handle,)
    k32.CloseHandle.restype = wintypes.BOOL
    k32.LocalFree.argtypes = (pointer,)
    k32.LocalFree.restype = pointer
    return k32


@functools.cache
def _advapi32() -> Any:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    )
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    return adv


def _invalid_handle() -> int:
    import ctypes

    return int(ctypes.c_void_p(-1).value or 0)


def _win_error() -> OSError:
    assert sys.platform == "win32"
    import ctypes

    return ctypes.WinError(ctypes.get_last_error())


def _cancel_io(handle: int) -> None:
    _kernel32().CancelIoEx(handle, None)


# Windows has no read timeout on a synchronous pipe handle, so a timer cancels a call the client leaves hanging.
@contextlib.contextmanager
def _deadline(handle: int, seconds: float = KEEPALIVE_TIMEOUT_S) -> Iterator[None]:
    timer = threading.Timer(seconds, _cancel_io, (handle,))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()


class _PipeIO(io.RawIOBase):
    def __init__(self, handle: int) -> None:
        super().__init__()
        self._handle = handle

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        assert sys.platform == "win32"
        import ctypes
        from ctypes import wintypes

        view = memoryview(buffer).cast("B")
        if len(view) == 0:
            return 0
        target = (ctypes.c_char * len(view)).from_buffer(view)
        count = wintypes.DWORD()
        with _deadline(self._handle):
            done = _kernel32().ReadFile(self._handle, target, len(view), ctypes.byref(count), None)
        if done:
            return int(count.value)
        error = ctypes.get_last_error()
        if error in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA, _ERROR_PIPE_NOT_CONNECTED):
            return 0
        if error == _ERROR_OPERATION_ABORTED:
            raise TimeoutError("timed out reading from the pipe")
        raise _win_error()

    def write(self, data: Any) -> int:
        assert sys.platform == "win32"
        import ctypes
        from ctypes import wintypes

        view = memoryview(data).cast("B")
        total = 0
        while total < len(view):
            chunk = bytes(view[total : total + _PIPE_BUFFER])
            count = wintypes.DWORD()
            with _deadline(self._handle):
                done = _kernel32().WriteFile(self._handle, chunk, len(chunk), ctypes.byref(count), None)
            if not done:
                if ctypes.get_last_error() == _ERROR_OPERATION_ABORTED:
                    raise TimeoutError("timed out writing to the pipe")
                raise _win_error()
            total += int(count.value)
        return total


class _PipeDropWatch:
    def __init__(self, handle: int, cancel: threading.Event) -> None:
        self._handle = handle
        self._cancel = cancel
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="pipe-drop-watch", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        k32 = _kernel32()
        while not self._stop.wait(0.25):
            if not k32.PeekNamedPipe(self._handle, None, 0, None, None, None):
                self._cancel.set()
                return

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()


class _PipeHandler(LocalHandler):
    drop_watch: _PipeDropWatch | None = None

    def setup(self) -> None:
        raw = _PipeIO(self.request)
        self.rfile = io.BufferedReader(raw)
        self.wfile = cast(Any, raw)

    def finish(self) -> None:
        assert sys.platform == "win32"
        k32 = _kernel32()
        with contextlib.suppress(OSError, ValueError):
            self.wfile.flush()
        with _deadline(self.request):
            k32.FlushFileBuffers(self.request)
        with contextlib.suppress(OSError, ValueError):
            self.rfile.close()

    def watch_drop(self, cancel: threading.Event) -> None:
        self.drop_watch = _PipeDropWatch(self.request, cancel)

    def unwatch_drop(self) -> None:
        watch, self.drop_watch = self.drop_watch, None
        if watch is not None:
            watch.stop()


class _PipeConnection:
    def __init__(self, handle: int) -> None:
        self.handle = handle

    def serve(self, front: Front) -> None:
        try:
            _PipeHandler(self.handle, "local", front, pipe_peer(self.handle))
        finally:
            self.discard()

    def discard(self) -> None:
        _kernel32().CloseHandle(self.handle)


class _PipeTransport:
    name: str
    _attributes: Any
    _descriptor: Any

    def __init__(self, name: str) -> None:
        if sys.platform != "win32":
            raise OSError("no named pipes here")
        import ctypes
        from ctypes import wintypes

        from ..net import private_files

        class SecurityAttributes(ctypes.Structure):
            _fields_ = (("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wintypes.BOOL))

        self.name = name
        sddl = f"D:P(A;;0x12019f;;;{private_files._user_sid()})(A;;GA;;;SY)"
        descriptor = ctypes.c_void_p()
        if not _advapi32().ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, _SDDL_REVISION_1, ctypes.byref(descriptor), None):
            raise _win_error()
        self._descriptor = descriptor
        self._attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        self._pending: int | None = None
        try:
            self._pending = self._create(first=True)
        except BaseException:
            _kernel32().LocalFree(descriptor)
            raise

    def _create(self, first: bool) -> int:
        import ctypes

        flags = _PIPE_ACCESS_DUPLEX | (_FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        mode = _PIPE_TYPE_BYTE | _PIPE_WAIT | _PIPE_REJECT_REMOTE_CLIENTS
        handle = _kernel32().CreateNamedPipeW(
            self.name, flags, mode, _PIPE_UNLIMITED_INSTANCES, _PIPE_BUFFER, _PIPE_BUFFER, 0, ctypes.byref(self._attributes)
        )
        if handle is None or handle == _invalid_handle():
            raise _win_error()
        return int(handle)

    def accept(self) -> _Connection | None:
        assert sys.platform == "win32"
        import ctypes

        k32 = _kernel32()
        handle = self._pending
        if handle is None:
            handle = self._create(first=False)
        self._pending = None
        if not k32.ConnectNamedPipe(handle, None) and ctypes.get_last_error() != _ERROR_PIPE_CONNECTED:
            k32.CloseHandle(handle)
            return None
        try:
            self._pending = self._create(first=False)
        except OSError:
            self._pending = None
            k32.CloseHandle(handle)
            raise
        return _PipeConnection(handle)

    def wake(self) -> None:
        k32 = _kernel32()
        client = k32.CreateFileW(self.name, _PIPE_CLIENT_ACCESS, 0, None, _OPEN_EXISTING, 0, None)
        if client is not None and client != _invalid_handle():
            k32.CloseHandle(client)

    def close(self) -> None:
        k32 = _kernel32()
        pending, self._pending = self._pending, None
        if pending is not None:
            k32.CloseHandle(pending)
        k32.LocalFree(self._descriptor)


class LocalListener:
    def __init__(self, front: Front, endpoint: str, log: Callable[[str], None]) -> None:
        self.front = front
        self.endpoint = endpoint
        self.log = log
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None
        self._transport: _Transport = _PipeTransport(endpoint) if sys.platform == "win32" else _UnixTransport(endpoint)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._accept_loop, name="local-accept", daemon=True)
            self._thread.start()

    def _accept_loop(self) -> None:
        while not self._closing.is_set():
            try:
                connection = self._transport.accept()
            except OSError as e:
                if self._closing.is_set():
                    return
                self.log(f"local endpoint accept failed: {e}")
                self._closing.wait(_RETRY_S)
                continue
            if connection is None:
                continue
            if self._closing.is_set():
                connection.discard()
                return
            threading.Thread(target=self._serve, args=(connection,), name="local-conn", daemon=True).start()

    def _serve(self, connection: _Connection) -> None:
        try:
            connection.serve(self.front)
        except OSError:
            return
        except Exception as e:  # noqa: BLE001 - one connection's failure never reaches the listener
            self.log(f"local connection failed: {type(e).__name__}: {e}")

    def close(self) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        thread = self._thread
        if thread is not None:
            self._transport.wake()
            thread.join(_ACCEPT_JOIN_S)
        self._transport.close()


def open_local(front: Front, home: str, port: int, log: Callable[[str], None]) -> LocalListener | None:
    try:
        endpoint = endpoint_for(home, port)
        if endpoint is None:
            log("no local endpoint on this platform or the path is too long; serving HTTP only")
            return None
        return LocalListener(front, endpoint, log)
    except Exception as e:  # noqa: BLE001 - the local endpoint is optional; the TCP listener keeps serving
        log(f"local endpoint not opened: {type(e).__name__}: {e}")
        return None

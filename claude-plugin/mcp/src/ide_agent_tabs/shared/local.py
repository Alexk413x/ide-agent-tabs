from __future__ import annotations

import contextlib
import functools
import io
import os
import socket
import stat
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any, Callable, Protocol, cast

from ..files import ensure_private_dir
from .front import KEEPALIVE_TIMEOUT_S, Front, Handler
from .peer import Peer, endpoint_for, pipe_peer, still, unix_peer

Log = Callable[[str], None]
_ACCEPT_JOIN_S = 2.0
_RETRY_S = 1.0
POOL_SIZE = 64
_LOG_LIMIT = 64
_PIPE_ACCESS_DUPLEX = 0x3
_WRITE_DAC = 0x00040000
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_PIPE_TYPE_BYTE = 0x0
_PIPE_WAIT = 0x0
_PIPE_REJECT_REMOTE_CLIENTS = 0x8
_PIPE_BUFFER = 65536
_SDDL_REVISION_1 = 1
_DACL_SECURITY_INFORMATION = 0x4
_ACCESS_WHILE_CREATING = 0x12019F
_ACCESS_AFTER_CREATING = 0x12019B
_ERROR_BROKEN_PIPE = 109
_ERROR_NO_DATA = 232
_ERROR_PIPE_NOT_CONNECTED = 233
_ERROR_PIPE_CONNECTED = 535
_ERROR_OPERATION_ABORTED = 995


class _OnceLog:
    def __init__(self, log: Log) -> None:
        self._log = log
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def __call__(self, message: str) -> None:
        with self._lock:
            if message in self._seen or len(self._seen) >= _LOG_LIMIT:
                return
            self._seen.add(message)
        self._log(message)


class LocalHandler(Handler):
    def __init__(self, request: Any, client_address: Any, server: Front, peer: Peer) -> None:
        self.peer = peer
        super().__init__(request, client_address, server)

    def read_request(self) -> bool:
        return super().read_request() and still(self.peer) is not None

    def connection_pid(self, hint: int | None) -> int | None:
        return still(self.peer)


def _named(capture: Callable[[Any], Peer | None], connection: Any) -> Peer | None:
    try:
        peer = capture(connection)
    except Exception:  # noqa: BLE001 - a caller the kernel call can't name is refused
        return None
    return peer if peer is not None and peer.start_raw is not None else None


class _Transport(Protocol):
    def start(self, front: Front, log: Log) -> None: ...

    def close(self) -> None: ...


def _unix_socket() -> socket.socket:
    if sys.platform == "win32":
        raise OSError("no Unix sockets here")
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


class _UnixTransport:
    def __init__(self, path: str) -> None:
        self.path = path
        self._thread: threading.Thread | None = None
        self._closing = threading.Event()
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

    def start(self, front: Front, log: Log) -> None:
        self._thread = threading.Thread(target=self._accept_loop, args=(front, log), name="local-accept", daemon=True)
        self._thread.start()

    def _accept_loop(self, front: Front, log: Log) -> None:
        closing = self._closing
        while not closing.is_set():
            try:
                sock, _ = self.sock.accept()
            except Exception as e:  # noqa: BLE001 - the loop outlives any one accept failure
                if closing.is_set():
                    return
                log(f"local endpoint accept failed: {type(e).__name__}: {e}")
                closing.wait(_RETRY_S)
                continue
            peer = None if closing.is_set() else _named(unix_peer, sock)
            if peer is None:
                self._discard(sock)
                continue
            threading.Thread(target=self._serve, args=(sock, peer, front, log), name="local-conn", daemon=True).start()

    def _serve(self, sock: socket.socket, peer: Peer, front: Front, log: Log) -> None:
        try:
            LocalHandler(sock, "local", front, peer)
        except OSError:
            return
        except Exception as e:  # noqa: BLE001 - one connection's failure never reaches the listener
            log(f"local connection failed: {type(e).__name__}: {e}")
        finally:
            self._discard(sock)

    @staticmethod
    def _discard(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_WR)
        sock.close()

    def _wake(self) -> None:
        with contextlib.suppress(OSError), _unix_socket() as sock:
            sock.settimeout(1.0)
            sock.connect(self.path)

    def close(self) -> None:
        self._closing.set()
        thread = self._thread
        if thread is not None:
            self._wake()
            thread.join(_ACCEPT_JOIN_S)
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
    k32.DisconnectNamedPipe.argtypes = (handle,)
    k32.DisconnectNamedPipe.restype = wintypes.BOOL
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
    adv.SetKernelObjectSecurity.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p)
    adv.SetKernelObjectSecurity.restype = wintypes.BOOL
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


class _PipePool:
    name: str
    _handles: list[int]
    _threads: dict[int, threading.Thread]
    _closing: threading.Event

    def __init__(self, name: str, size: int = POOL_SIZE) -> None:
        if sys.platform != "win32":
            raise OSError("no named pipes here")
        import ctypes
        from ctypes import wintypes

        from ..net import private_files

        class SecurityAttributes(ctypes.Structure):
            _fields_ = (("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wintypes.BOOL))

        self.name = name
        self._handles = []
        self._threads = {}
        self._closing = threading.Event()
        sid = private_files._user_sid()
        # Creating an instance needs FILE_CREATE_PIPE_INSTANCE (0x4), so the DACL grants it only while the pool is built.
        # The tightened DACL then keeps every other process, the same user's included, from adding an instance.
        building = ctypes.c_void_p()
        built = ctypes.c_void_p()
        try:
            for sddl, target in (
                (f"D:P(A;;{_ACCESS_WHILE_CREATING:#x};;;{sid})(A;;GA;;;SY)", building),
                (f"D:P(A;;{_ACCESS_AFTER_CREATING:#x};;;{sid})(A;;GA;;;SY)", built),
            ):
                if not _advapi32().ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, _SDDL_REVISION_1, ctypes.byref(target), None):
                    raise _win_error()
            attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), building, False)
            for index in range(size):
                self._handles.append(self._create(attributes, size, first=index == 0))
            if not _advapi32().SetKernelObjectSecurity(self._handles[0], _DACL_SECURITY_INFORMATION, built):
                raise _win_error()
        except BaseException:
            self._release()
            raise
        finally:
            for descriptor in (building, built):
                if descriptor.value:
                    _kernel32().LocalFree(descriptor)

    def _create(self, attributes: Any, size: int, first: bool) -> int:
        import ctypes

        flags = _PIPE_ACCESS_DUPLEX | _WRITE_DAC | (_FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        mode = _PIPE_TYPE_BYTE | _PIPE_WAIT | _PIPE_REJECT_REMOTE_CLIENTS
        handle = _kernel32().CreateNamedPipeW(self.name, flags, mode, size, _PIPE_BUFFER, _PIPE_BUFFER, 0, ctypes.byref(attributes))
        if handle is None or handle == _invalid_handle():
            raise _win_error()
        return int(handle)

    def start(self, front: Front, log: Log) -> None:
        for handle in self._handles:
            thread = threading.Thread(target=self._instance, args=(handle, front, log), name="local-pipe", daemon=True)
            self._threads[handle] = thread
            thread.start()

    def _instance(self, handle: int, front: Front, log: Log) -> None:
        assert sys.platform == "win32"
        import ctypes

        k32 = _kernel32()
        closing = self._closing
        while not closing.is_set():
            try:
                error = 0 if k32.ConnectNamedPipe(handle, None) else ctypes.get_last_error()
                if closing.is_set():
                    return
                if error in (0, _ERROR_PIPE_CONNECTED):
                    self._serve(handle, front, log)
                elif error not in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA, _ERROR_PIPE_NOT_CONNECTED):
                    log(f"local endpoint accept failed: {ctypes.WinError(error)}")
                    closing.wait(_RETRY_S)
                k32.DisconnectNamedPipe(handle)
            except Exception as e:  # noqa: BLE001 - the instance outlives any one failure
                log(f"local pipe instance failed: {type(e).__name__}: {e}")
                closing.wait(_RETRY_S)

    @staticmethod
    def _serve(handle: int, front: Front, log: Log) -> None:
        peer = _named(pipe_peer, handle)
        if peer is None:
            return
        try:
            _PipeHandler(handle, "local", front, peer)
        except OSError:
            return
        except Exception as e:  # noqa: BLE001 - one connection's failure never reaches the instance
            log(f"local connection failed: {type(e).__name__}: {e}")

    def _release(self) -> None:
        k32 = _kernel32()
        for handle in self._handles:
            thread = self._threads.get(handle)
            if thread is None or not thread.is_alive():
                k32.CloseHandle(handle)

    def close(self) -> None:
        self._closing.set()
        k32 = _kernel32()
        running = [(handle, thread) for handle, thread in self._threads.items() if thread.is_alive()]
        deadline = time.monotonic() + _ACCEPT_JOIN_S
        while running and time.monotonic() < deadline:
            for handle, thread in running:
                k32.CancelIoEx(handle, None)
                thread.join(0.01)
            running = [(handle, thread) for handle, thread in running if thread.is_alive()]
        self._release()


class LocalListener:
    def __init__(self, front: Front, endpoint: str, log: Log) -> None:
        self.front = front
        self.endpoint = endpoint
        self.log: Log = _OnceLog(log)
        self._closing = threading.Event()
        self._started = False
        self._transport: _Transport = _PipePool(endpoint) if sys.platform == "win32" else _UnixTransport(endpoint)

    def start(self) -> None:
        if not self._started:
            self._started = True
            self._transport.start(self.front, self.log)

    def close(self) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        self._transport.close()


def open_local(front: Front, home: str, port: int, log: Log) -> LocalListener | None:
    try:
        endpoint = endpoint_for(home, port)
        if endpoint is None:
            log("no local endpoint on this platform or the path is too long; serving HTTP only")
            return None
        return LocalListener(front, endpoint, log)
    except Exception as e:  # noqa: BLE001 - the local endpoint is optional; the TCP listener keeps serving
        log(f"local endpoint not opened: {type(e).__name__}: {e}")
        return None
